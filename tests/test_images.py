"""
Images tab (images.py): the scan's sync, skipped screenshot folders, albums by folder, thumbnails.

    docker run --rm -v "$PWD":/app -w /app lustr:0.1.0 python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import images                                         # noqa: E402


def _jpeg(path, size=(200, 100), orientation=None):
    from PIL import Image
    os.makedirs(os.path.dirname(path), exist_ok=True)
    im = Image.new('RGB', size, (200, 30, 30))
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation
        im.save(path, 'JPEG', exif=exif)
    else:
        im.save(path, 'JPEG')


class Images(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='lustr-img-')
        self.root = os.path.join(self.dir, 'Lib')
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)')
        images.ensure_schema(self.conn)

    def add(self, *rel):
        paths = []
        for r in rel:
            p = os.path.join(self.root, r)
            _jpeg(p)
            paths.append(p)
        return paths

    def sync(self, paths):
        return images.sync(self.conn, 'Lib', [self.root], paths)

    def test_sync_adds_marks_gone_and_brings_back(self):
        a, b = self.add('Set A/1.jpg', 'Set A/2.jpg')
        self.assertEqual(self.sync([a, b])['added'], 2)
        self.assertEqual(self.sync([a])['removed'], 1)
        self.assertEqual(len(images.album_images(self.conn, os.path.dirname(a))), 1)
        self.assertEqual(self.sync([a, b])['restored'], 1)
        self.assertEqual(self.sync([a, b]), {'added': 0, 'removed': 0, 'restored': 0, 'moved': 0})

    def test_an_offline_root_is_left_alone(self):
        a, = self.add('Set A/1.jpg')
        self.sync([a])
        images.sync(self.conn, 'Lib', [], [])                     # this root wasn't walked
        self.assertEqual(len(images.album_images(self.conn, os.path.dirname(a))), 1)

    def test_screenshot_folders_are_skipped_at_any_depth(self):
        self.sync(self.add('Set A/1.jpg', 'Set A/Screens/s1.jpg', 'Set B/thumbnails/x/t.jpg', 'SCREENSHOTS/z.jpg',
                           'Straight screens/q.jpg'))
        self.assertEqual([a['name'] for a in images.albums(self.conn, ['Lib'])], ['Set A'])
        self.assertEqual(images.counts(self.conn, ['Lib']), {'Lib': 1})
        images.set_skip_folders(self.conn, ['Screens'])                      # applies at once, no rescan
        self.assertEqual(sorted(a['name'] for a in images.albums(self.conn, ['Lib'])), ['SCREENSHOTS', 'Set A', 'x'])
        self.assertTrue(images.skipped('/m/Lib/Straight screens', '/m/Lib', {'screens'}))        # a word in the name
        self.assertFalse(images.skipped('/m/Lib/Screensaver Shoot', '/m/Lib', {'screens'}))     # not a whole word

    def test_albums_name_same_named_folders_by_their_parent_and_sort(self):
        self.sync(self.add('Kat/Images/1.jpg', 'Kat/Images/2.jpg', 'Aspen/Images/1.jpg', 'Solo/img10.jpg', 'Solo/img2.jpg'))
        names = [a['name'] for a in images.albums(self.conn, ['Lib'])]
        self.assertEqual(names, ['Aspen / Images', 'Kat / Images', 'Solo'])
        self.assertEqual(images.albums(self.conn, ['Lib'], sort='count')[0]['name'], 'Kat / Images')
        solo = [i['filename'] for i in images.album_images(self.conn, os.path.join(self.root, 'Solo'))]
        self.assertEqual(solo, ['img2.jpg', 'img10.jpg'])                       # natural order
        self.assertEqual(images.albums(self.conn, ['Lib'], q='aspen')[0]['count'], 1)
        self.assertEqual(images.albums(self.conn, ['Other']), [])

    def test_cover_and_favorites(self):
        a, b = self.add('Set/1.jpg', 'Set/2.jpg')
        self.sync([a, b])
        folder = os.path.dirname(a)
        ids = [i['id'] for i in images.album_images(self.conn, folder)]
        self.assertEqual(images.albums(self.conn, ['Lib'])[0]['cover_id'], ids[0])     # first by name
        images.set_cover(self.conn, folder, ids[1])
        images.set_favorite(self.conn, folder=folder, on=True)
        images.set_favorite(self.conn, ids=[ids[0]], on=True)
        al = images.albums(self.conn, ['Lib'])[0]
        self.assertEqual((al['cover_id'], al['favorite']), (ids[1], True))
        self.assertTrue(images.album_images(self.conn, folder)[0]['favorite'])

    def test_thumbnail_follows_the_exif_rotation(self):
        p = os.path.join(self.root, 'Rot/r.jpg')
        _jpeg(p, size=(200, 100), orientation=6)                            # stored sideways
        self.sync([p])
        iid = images.album_images(self.conn, os.path.dirname(p))[0]['id']
        out = images.thumb(self.conn, iid, self.dir)
        self.assertTrue(out and out.endswith('.webp') and os.path.exists(out))
        self.assertEqual(images.album_images(self.conn, os.path.dirname(p))[0]['width'], 100)   # upright: 100 x 200
        self.assertEqual(images.thumb(self.conn, iid, self.dir), out)                           # made once

    def test_gone_or_unknown_images_are_not_served(self):
        a, = self.add('Set/1.jpg')
        self.sync([a])
        iid = images.album_images(self.conn, os.path.dirname(a))[0]['id']
        self.assertIsNotNone(images.get(self.conn, iid))
        self.sync([])
        self.assertIsNone(images.get(self.conn, iid))
        self.assertIsNone(images.get(self.conn, 9999))
        self.assertIsNone(images.thumb(self.conn, iid, self.dir))

    def zip(self, rel, names, mtime=None):
        src = os.path.join(self.dir, 'src.jpg')
        _jpeg(src)
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with zipfile.ZipFile(p, 'w') as z:
            for n in names:
                z.write(src, n)
        if mtime:
            os.utime(p, (mtime, mtime))
        return p

    def test_a_zip_is_an_album_read_without_unpacking(self):
        p = self.zip('Set One.zip', ['1.jpg', '2.jpg', 'notes.txt', '__MACOSX/._1.jpg', '../out.jpg'])
        self.assertEqual(self.sync([p])['added'], 2)
        al = images.albums(self.conn, ['Lib'])
        self.assertEqual([(a['name'], a['count']) for a in al], [('Set One', 2)])
        items = images.album_images(self.conn, p)
        self.assertEqual([i['filename'] for i in items], ['1.jpg', '2.jpg'])
        self.assertTrue(images.archived(self.conn, items[0]['id']).startswith(b'\xff\xd8'))        # a JPEG
        out = images.thumb(self.conn, items[0]['id'], self.dir)
        self.assertTrue(out and os.path.exists(out))
        self.assertEqual(images.album_images(self.conn, p)[0]['width'], 200)

    def test_a_zip_folder_inside_is_its_own_album_and_can_be_skipped(self):
        p = self.zip('Set.zip', ['pics/1.jpg', 'thumbs/1.jpg'])
        self.sync([p])
        self.assertEqual([a['name'] for a in images.albums(self.conn, ['Lib'])], ['pics'])
        self.assertEqual(images.counts(self.conn, ['Lib']), {'Lib': 1})

    def test_a_plain_image_has_no_archived_bytes(self):
        a, = self.add('Set/1.jpg')
        self.sync([a])
        self.assertIsNone(images.archived(self.conn, images.album_images(self.conn, os.path.dirname(a))[0]['id']))

    def test_a_zip_is_only_read_again_when_it_changes(self):
        p = self.zip('Set.zip', ['1.jpg'], mtime=1000)
        self.sync([p])
        reads = []
        real, images._read_zip = images._read_zip, lambda z: reads.append(z) or real(z)
        self.addCleanup(setattr, images, '_read_zip', real)
        self.assertEqual(self.sync([p]), {'added': 0, 'removed': 0, 'restored': 0, 'moved': 0})
        self.assertEqual(reads, [])
        first = images.album_images(self.conn, p)[0]
        self.zip('Set.zip', ['2.jpg'] + ['1.jpg'], mtime=2000)
        self.assertEqual(self.sync([p])['added'], 1)
        self.assertEqual(reads, [p])
        self.assertEqual([i['mtime'] for i in images.album_images(self.conn, p)], [2000, 2000])    # a new thumbnail URL
        self.assertEqual(images.album_images(self.conn, p)[0]['id'], first['id'])                  # favorites stay

    def test_a_removed_zip_goes_and_comes_back_and_an_unreadable_one_is_left_alone(self):
        p = self.zip('Set.zip', ['1.jpg'], mtime=1000)
        self.sync([p])
        self.assertEqual(self.sync([])['removed'], 1)
        self.assertEqual(self.sync([p])['restored'], 1)
        os.remove(p)                                                        # stat fails, e.g. the share dropped
        self.assertEqual(self.sync([p]), {'added': 0, 'removed': 0, 'restored': 0, 'moved': 0})

    def test_a_bad_or_half_downloaded_zip_is_skipped_until_it_changes(self):
        p = os.path.join(self.root, 'Broken.zip')
        os.makedirs(self.root, exist_ok=True)
        with open(p, 'wb') as f:
            f.write(b'not a zip')
        self.assertEqual(self.sync([p])['added'], 0)
        os.remove(p)
        self.zip('Broken.zip', ['1.jpg'], mtime=int(time.time()) - 60)
        self.assertEqual(self.sync([p])['added'], 1)

    def test_file_info_gives_the_paths(self):
        a, = self.add('Set/1.jpg')
        z = self.zip('Pack.zip', ['pics/1.jpg', 'pics/2.jpg'])
        self.sync([a, z])
        one = images.image_info(self.conn, images.album_images(self.conn, os.path.dirname(a))[0]['id'])
        self.assertEqual((one['path'], one['archive'], one['library']), (a, None, 'Lib'))
        inner = os.path.join(z, 'pics')
        two = images.image_info(self.conn, images.album_images(self.conn, inner)[1]['id'])
        self.assertEqual((two['path'], two['archive'], two['member']), (os.path.join(inner, '2.jpg'), z, 'pics/2.jpg'))
        al = images.album_info(self.conn, inner)
        self.assertEqual((al['path'], al['count'], al['archive']), (inner, 2, z))
        self.assertIsNone(images.album_info(self.conn, '/nowhere'))
        self.assertIsNone(images.image_info(self.conn, 9999))

    # ----- album details -----
    def albums3(self):
        a, b, c, d = self.add('Kat Set/1.jpg', 'Beach/1.jpg', 'Beach/2.jpg', 'Zed/1.jpg')
        self.sync([a, b, c, d])
        return [os.path.dirname(x) for x in (a, b, d)]

    def test_rename_and_metadata_for_one_or_several_albums(self):
        kat, beach, zed = self.albums3()
        images.set_album_meta(self.conn, [kat], updates={'title': 'Kat at Home', 'year': '2021'},
                              add={'cast': ['Kat Doe'], 'tags': ['outdoor'], 'site': ['ExampleSite']})
        images.set_album_meta(self.conn, [kat, beach], add={'tags': ['Outdoor', 'bikini'], 'cast': ['Ann Roe']})
        m = images.album_meta(self.conn)
        self.assertEqual(m[kat]['tags'], ['bikini', 'outdoor'])                         # 'Outdoor' not added twice
        self.assertEqual(m[beach]['cast'], ['Ann Roe'])
        self.assertEqual(m[kat]['year'], ['2021'])
        self.assertEqual(images.album_title(self.conn, kat), 'Kat at Home')
        images.set_album_meta(self.conn, [kat, beach], remove={'cast': ['Ann Roe']}, updates={'year': ''})
        m = images.album_meta(self.conn)
        self.assertEqual(m[kat]['cast'], ['Kat Doe'])
        self.assertNotIn('cast', m.get(beach, {}))
        self.assertNotIn('year', m[kat])
        images.set_album_meta(self.conn, [kat], updates={'title': ''})                 # back to the folder's name
        self.assertEqual(images.album_title(self.conn, kat), 'Kat Set')

    def test_search_filter_sort_and_pages(self):
        kat, beach, zed = self.albums3()
        images.set_album_meta(self.conn, [kat], add={'cast': ['Zoe Moe'], 'tags': ['indoor'], 'site': ['SiteA']})
        images.set_album_meta(self.conn, [zed], add={'cast': ['Amy Lee'], 'tags': ['outdoor']})
        images.set_album_meta(self.conn, [beach], updates={'title': '#1 Beach'})
        names = lambda **k: [a['name'] for a in images.albums(self.conn, ['Lib'], **k)]
        self.assertEqual(names(), ['#1 Beach', 'Kat Set', 'Zed'])
        self.assertEqual(names(sort='cast'), ['Zed', 'Kat Set', '#1 Beach'])           # no cast: last
        self.assertEqual(names(sort='count')[0], '#1 Beach')
        self.assertEqual(names(q='zoe'), ['Kat Set'])                                  # any value is searched
        self.assertEqual(names(q='beach'), ['#1 Beach'])
        self.assertEqual(names(tags='outdoor'), ['Zed'])
        self.assertEqual(names(tags_exclude='outdoor'), ['#1 Beach', 'Kat Set'])
        self.assertEqual(names(sites='sitea'), ['Kat Set'])
        self.assertEqual(names(cast='amy lee'), ['Zed'])
        page = images.listing(self.conn, ['Lib'], 'name', '', page=2, limit=2)
        self.assertEqual(([a['name'] for a in page['albums']], page['total']), (['Zed'], 3))
        self.assertEqual(page['letters'], [{'letter': '#', 'index': 0}, {'letter': 'K', 'index': 1}, {'letter': 'Z', 'index': 2}])
        self.assertTrue(page['albums'][0]['cover_id'])
        self.assertEqual(images.listing(self.conn, ['Lib'], 'cast')['letters'], [{'letter': 'A', 'index': 0}, {'letter': 'Z', 'index': 1}])
        self.assertEqual(images.filter_counts(self.conn, ['Lib']), {'tags': {'indoor': 1, 'outdoor': 1}, 'sites': {'sitea': 1}})   # new values: house format

    def _videos(self, *paths):
        self.conn.execute('CREATE TABLE IF NOT EXISTS file_versions (path TEXT PRIMARY KEY, video_id TEXT, is_preferred INTEGER, deleted_at TEXT)')
        for i, p in enumerate(paths):
            p = p if os.path.isabs(p) else os.path.join(self.root, p)
            self.conn.execute('INSERT INTO file_versions VALUES (?, ?, 1, NULL)', (p, f'v{i}'))
        self.conn.commit()

    def _names(self, rows):
        return [os.path.basename(p) for _v, p in rows]

    def test_linking_and_suggesting_videos(self):
        a, = self.add('Set Kat/pics/1.jpg')
        self.sync([a])
        album = os.path.dirname(a)
        self._videos('Set Kat/kat.mp4', 'Set Kat/pics/x.mp4', 'Other/far.mp4', 'Elsewhere/Kat Doe - Beach.mp4')
        self.assertEqual(self._names(images.suggest_videos(self.conn, album)), ['kat.mp4', 'Kat Doe - Beach.mp4', 'x.mp4'])   # named like it, then its own folder
        images.link_videos(self.conn, album, ['v0'])
        self.assertEqual(images.linked_videos(self.conn, album), [('v0', os.path.join(self.root, 'Set Kat/kat.mp4'))])
        self.assertEqual(self._names(images.suggest_videos(self.conn, album)), ['Kat Doe - Beach.mp4', 'x.mp4'])
        self.assertEqual(images.albums_of_video(self.conn, 'v0'), [{'folder': album, 'name': 'pics'}])
        self.assertEqual(images.linked_video_ids(self.conn, ['Lib']), ['v0'])          # the 📷 on its card
        self.assertEqual(images.linked_video_ids(self.conn, ['Other']), [])             # an album you can't see: none
        images.link_videos(self.conn, album, ['v0'], on=False)
        self.assertEqual(images.linked_videos(self.conn, album), [])
        self.assertEqual(images.linked_video_ids(self.conn, ['Lib']), [])

    def test_its_own_folder_and_the_ones_next_to_it(self):
        a, = self.add('Misc/pics/1.jpg')
        self.sync([a])
        self._videos('Misc/a.mp4', 'Misc/pics/b.mp4', 'Far/away/c.mp4')
        self.assertEqual(set(self._names(images.suggest_videos(self.conn, os.path.dirname(a)))), {'b.mp4', 'a.mp4'})

    def test_a_zip_named_for_the_performer_finds_their_videos(self):
        z = self.zip('Photos/jane_roe_2.zip', ['123456_hd/1.jpg'])
        self.sync([z])
        album = os.path.join(z, '123456_hd')
        self._videos('New/Jane Roe - Pool Day_s01_JaneRoe_2160p.mp4', 'Other/jane_roe_2_720p.mp4', 'Jane Doe - Hike.mp4',
                     'lots_of_others_1080p.mp4', os.path.join(self.dir, 'Out', 'Jane Roe outside.mp4'))
        got = self._names(images.suggest_videos(self.conn, album))
        self.assertEqual(set(got[:2]), {'Jane Roe - Pool Day_s01_JaneRoe_2160p.mp4', 'jane_roe_2_720p.mp4'})
        self.assertNotIn('Jane Doe - Hike.mp4', got)                                  # one name in common isn't enough
        self.assertNotIn('lots_of_others_1080p.mp4', got)
        self.assertIn('Jane Roe outside.mp4', got)                                    # found anywhere, ranked after
        images.set_album_meta(self.conn, [album], add={'cast': ['Ann Lee']})
        self.conn.execute("INSERT INTO file_versions VALUES (?, 'vw', 1, NULL)", (os.path.join(self.root, 'x/y/whatever.mp4'),))
        self.conn.execute('CREATE TABLE video_cast (id INTEGER PRIMARY KEY, value TEXT)')
        self.conn.execute('CREATE TABLE video_cast_junction (video_id TEXT, cast_id INTEGER)')
        self.conn.execute("INSERT INTO video_cast VALUES (1, 'Ann Lee')")
        self.conn.execute("INSERT INTO video_cast_junction VALUES ('vw', 1)")
        self.conn.commit()
        self.assertIn('whatever.mp4', self._names(images.suggest_videos(self.conn, album)))  # the album's cast

    def test_search_puts_the_videos_near_the_album_first(self):
        a, = self.add('Set/pics/1.jpg')
        self.sync([a])
        self._videos(os.path.join(self.dir, 'Out', 'Kim scene.mp4'), 'Set/pics/Kim one.mp4', 'Set/Kim two.mp4', 'Lib2/x/Kim three.mp4', 'Nope.mp4')
        got = self._names(images.search_videos(self.conn, os.path.dirname(a), 'kim'))
        self.assertEqual(got, ['Kim one.mp4', 'Kim two.mp4', 'Kim three.mp4', 'Kim scene.mp4'])
        self.assertEqual(images.search_videos(self.conn, os.path.dirname(a), '  '), [])

    def test_sizes_are_read_from_the_header(self):
        a, = self.add('S/wide.jpg')
        r = os.path.join(self.root, 'S/rot.jpg')
        _jpeg(r, size=(200, 100), orientation=6)
        z = self.zip('Z.zip', ['p.jpg'])
        self.sync([a, r, z])
        self.assertEqual(images.fill_sizes(self.conn, os.path.dirname(a)), 2)
        dims = {i['filename']: (i['width'], i['height']) for i in images.album_images(self.conn, os.path.dirname(a))}
        self.assertEqual(dims, {'wide.jpg': (200, 100), 'rot.jpg': (100, 200)})
        self.assertEqual(images.fill_sizes(self.conn, z), 1)
        self.assertEqual(images.fill_sizes(self.conn, z), 0)                            # once

    def test_album_covers_come_with_their_shape(self):
        a, = self.add('Set/1.jpg')
        self.sync([a])
        al = images.albums(self.conn, ['Lib'])[0]
        self.assertEqual((al['cover_w'], al['cover_h']), (200, 100))                 # read on the way

    def test_a_big_album_reads_the_first_sizes_now_in_name_order(self):
        paths = self.add(*[f'Big/{n}.jpg' for n in (10, 2, 1, 3)])
        self.sync(paths)
        folder = os.path.dirname(paths[0])
        self.assertEqual(images.fill_sizes(self.conn, folder, limit=2), 2)
        self.assertEqual({i['filename'] for i in images.album_images(self.conn, folder) if i['width']}, {'1.jpg', '2.jpg'})
        self.assertEqual(len(images.sizes(self.conn, folder)), 2)
        self.assertEqual(images.fill_sizes(self.conn, folder), 2)                       # the rest

    def test_an_older_database_gains_the_zip_columns(self):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE images (id INTEGER PRIMARY KEY, path TEXT UNIQUE, library TEXT, folder TEXT, '
                     'deleted_at TEXT)')
        images.ensure_schema(conn)
        images.ensure_schema(conn)
        self.assertTrue({'archive', 'member'} <= {r[1] for r in conn.execute('PRAGMA table_info(images)')})
        self.assertIn('title', {r[1] for r in conn.execute('PRAGMA table_info(image_albums)')})


class MovedPhotos(unittest.TestCase):
    """A folder moved (or split) on disk, within a library or to another one: the same photos, and the album's data goes along."""
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='lustr-mv-')
        self.a, self.b = os.path.join(self.dir, 'A'), os.path.join(self.dir, 'B')
        os.makedirs(self.a)
        os.makedirs(self.b)
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)')
        images.ensure_schema(self.conn)

    def photos(self, folder, names, size=(200, 100)):
        out = []
        for n in names:
            _jpeg(os.path.join(folder, n), size)
            out.append(os.path.join(folder, n))
        return out

    def walk(self, root):
        return [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]

    def scan(self, lib, root):
        return images.sync(self.conn, lib, [root], self.walk(root))

    def decorate(self, folder):
        """An album with everything an album can have."""
        c = self.conn
        ids = [i['id'] for i in images.album_images(c, folder)]
        images.set_cover(c, folder, ids[1])
        images.set_favorite(c, folder=folder, on=True)
        images.set_favorite(c, ids=[ids[0]], on=True)
        c.execute('UPDATE image_albums SET title = ? WHERE folder = ?', ('My shoot', folder))
        c.executemany('INSERT INTO image_album_meta (folder, field, value) VALUES (?, ?, ?)',
                      [(folder, 'cast', 'Jane Doe'), (folder, 'tags', 'outdoor')])
        images.link_videos(c, folder, ['v1'])
        c.commit()
        return ids

    def album(self, folder):
        c = self.conn
        return {'row': c.execute('SELECT favorite, cover_id, title FROM image_albums WHERE folder = ?', (folder,)).fetchone(),
                'meta': sorted(c.execute('SELECT field, value FROM image_album_meta WHERE folder = ?', (folder,)).fetchall()),
                'videos': [r[0] for r in c.execute('SELECT video_id FROM image_album_videos WHERE folder = ?', (folder,))]}

    def live(self, folder):
        return [(i['id'], i['favorite']) for i in images.album_images(self.conn, folder)]

    def move(self, src, dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)

    def test_a_folder_moved_to_another_library_keeps_its_photos_and_album(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg', '3.jpg'])
        self.scan('A', self.a)
        ids = self.decorate(old)
        before = self.album(old)
        new = os.path.join(self.b, 'Sets', 'Shoot')
        self.move(old, new)
        n = self.scan('B', self.b)                                # B first: A's rows still look live
        self.assertEqual((n['moved'], n['added']), (3, 0))
        self.assertEqual(sorted(i for i, _ in self.live(new)), sorted(ids))
        self.assertTrue(dict(self.live(new))[ids[0]])             # a photo's own favorite
        self.assertEqual(self.album(new), before)                 # title, favorite, cover, fields, videos
        self.assertEqual(self.album(old), {'row': None, 'meta': [], 'videos': []})
        lib = self.conn.execute('SELECT DISTINCT library FROM images').fetchall()
        self.assertEqual(lib, [('B',)])
        self.assertEqual(self.scan('A', self.a), {'added': 0, 'removed': 0, 'restored': 0, 'moved': 0})

    def test_the_other_order_too_old_library_scanned_first(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg'])
        self.scan('A', self.a)
        ids = self.decorate(old)
        new = os.path.join(self.b, 'Shoot')
        self.move(old, new)
        self.assertEqual(self.scan('A', self.a)['removed'], 2)    # gone from A...
        self.assertEqual(self.scan('B', self.b)['moved'], 2)      # ...and found in B
        self.assertEqual(sorted(i for i, _ in self.live(new)), sorted(ids))
        self.assertEqual(self.album(new)['row'][2], 'My shoot')

    def test_a_move_within_a_library(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg'])
        self.scan('A', self.a)
        ids = self.decorate(old)
        new = os.path.join(self.a, '2024', 'Shoot (renamed)')
        self.move(old, new)
        n = self.scan('A', self.a)
        self.assertEqual((n['moved'], n['added'], n['removed']), (2, 0, 0))
        self.assertEqual(sorted(i for i, _ in self.live(new)), sorted(ids))
        self.assertEqual(self.album(new)['meta'], [('cast', 'Jane Doe'), ('tags', 'outdoor')])

    def test_subfolders_split_into_different_folders_and_libraries(self):
        top = os.path.join(self.a, 'Model')
        x, y = os.path.join(top, 'Beach'), os.path.join(top, 'Studio')
        self.photos(x, ['1.jpg', '2.jpg'])
        self.photos(y, ['1.jpg', '2.jpg'], size=(300, 100))       # same names, other files
        self.scan('A', self.a)
        self.decorate(x)
        self.conn.execute('INSERT INTO image_albums (folder, title) VALUES (?, ?)', (y, 'Studio day'))
        self.conn.commit()
        nx, ny = os.path.join(self.b, 'Beach'), os.path.join(self.a, 'Elsewhere', 'Studio')
        self.move(x, nx)
        self.move(y, ny)
        self.scan('B', self.b)
        self.scan('A', self.a)
        self.assertEqual(self.album(nx)['row'][2], 'My shoot')
        self.assertEqual(self.album(ny)['row'][2], 'Studio day')
        self.assertEqual(len(self.live(nx)) + len(self.live(ny)), 4)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 4)   # no new rows

    def test_half_an_album_moved_both_halves_have_its_data(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg', '3.jpg', '4.jpg'])
        self.scan('A', self.a)
        ids = self.decorate(old)
        new = os.path.join(self.a, 'Shoot part 2')
        os.makedirs(new)
        for n in ('3.jpg', '4.jpg'):
            os.rename(os.path.join(old, n), os.path.join(new, n))
        self.assertEqual(self.scan('A', self.a)['moved'], 2)
        self.assertEqual(self.album(new)['meta'], self.album(old)['meta'])
        self.assertEqual(self.album(new)['row'][2], 'My shoot')
        self.assertIsNone(self.album(new)['row'][1])               # the cover (photo 2) stayed behind
        self.assertEqual(self.album(old)['row'][1], ids[1])

    def test_a_copy_is_new_photos(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg'])
        self.scan('A', self.a)
        self.decorate(old)
        self.photos(os.path.join(self.b, 'Shoot'), ['1.jpg', '2.jpg'])
        n = self.scan('B', self.b)
        self.assertEqual((n['added'], n['moved']), (2, 0))
        self.assertEqual(len(self.live(old)), 2)
        self.assertEqual(self.album(os.path.join(self.b, 'Shoot'))['row'], None)

    def test_one_same_named_file_in_a_new_folder_is_not_a_move(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg'])
        self.scan('A', self.a)
        os.remove(os.path.join(old, '1.jpg'))
        self.scan('A', self.a)                                     # 1.jpg gone
        self.photos(os.path.join(self.b, 'Other'), ['1.jpg', 'x.jpg', 'y.jpg'])
        self.assertEqual(self.scan('B', self.b)['moved'], 0)

    def test_an_offline_share_is_not_a_move(self):
        old = os.path.join(self.a, 'Shoot')
        self.photos(old, ['1.jpg', '2.jpg'])
        self.scan('A', self.a)
        self.photos(os.path.join(self.b, 'Shoot'), ['1.jpg', '2.jpg'])
        os.rename(self.a, self.a + '-offline')                     # A's share dropped: its files can't be seen
        self.assertEqual(self.scan('B', self.b)['moved'], 0)

    def test_a_moved_zip(self):
        old = os.path.join(self.a, 'set.zip')
        src = self.photos(os.path.join(self.dir, 'src'), ['1.jpg', '2.jpg'])
        with zipfile.ZipFile(old, 'w') as z:
            for p in src:
                z.write(p, os.path.basename(p))
        self.scan('A', self.a)
        ids = sorted(i['id'] for i in images.album_images(self.conn, old))
        self.conn.execute('INSERT INTO image_album_meta (folder, field, value) VALUES (?, ?, ?)', (old, 'tags', 'zip'))
        self.conn.commit()
        new = os.path.join(self.b, 'set.zip')
        self.move(old, new)
        self.assertEqual(self.scan('B', self.b)['moved'], 2)
        self.assertEqual(sorted(i['id'] for i in images.album_images(self.conn, new)), ids)
        self.assertEqual(self.album(new)['meta'], [('tags', 'zip')])
        self.assertEqual({r[0] for r in self.conn.execute('SELECT archive FROM images')}, {new})

    def test_relabel_a_folder_given_to_another_library_and_nested_folders(self):
        x = os.path.join(self.a, 'Shoot')
        inner = os.path.join(self.a, 'Inner')
        self.photos(x, ['1.jpg'])
        self.photos(inner, ['2.jpg'])
        self.scan('A', self.a)
        # A's folder now belongs to C, and A/Inner is library D's (inside it)
        n = images.relabel(self.conn, [('C', self.a), ('D', inner)])
        self.assertEqual(n, 2)
        got = dict(self.conn.execute('SELECT filename, library FROM images'))
        self.assertEqual(got, {'1.jpg': 'C', '2.jpg': 'D'})
        self.assertEqual(images.relabel(self.conn, [('C', self.a), ('D', inner)]), 0)


class Galleries(unittest.TestCase):
    """Your own groups of albums: the list shows the gallery instead of its albums; opening it shows them."""
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='lustr-gal-')
        self.root = os.path.join(self.dir, 'Lib')
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)')
        images.ensure_schema(self.conn)
        paths = []
        for album in ('Beach', 'Studio', 'Garden', 'Zoo'):
            for n in ('1.jpg', '2.jpg'):
                p = os.path.join(self.root, album, n)
                _jpeg(p)
                paths.append(p)
        images.sync(self.conn, 'Lib', [self.root], paths)
        self.f = {a: os.path.join(self.root, a) for a in ('Beach', 'Studio', 'Garden', 'Zoo')}

    def names(self, **kw):
        return [a['name'] for a in images.albums(self.conn, ['Lib'], **kw)]

    def test_a_gallery_takes_its_albums_out_of_the_list(self):
        g = images.gallery_add(self.conn, [self.f['Beach'], self.f['Studio']], name='Jane Doe')
        self.assertEqual(self.names(), ['Jane Doe', 'Garden', 'Zoo'])            # galleries first
        card = images.albums(self.conn, ['Lib'])[0]
        self.assertEqual((card['gallery'], card['albums'], card['count']), (g['id'], 2, 4))
        self.assertTrue(card['cover_id'])                                          # its first album's cover
        self.assertEqual(self.names(gallery=g['id']), ['Beach', 'Studio'])

    def test_search_finds_albums_inside_and_galleries_by_name(self):
        images.gallery_add(self.conn, [self.f['Beach']], name='Jane Doe')
        found = images.albums(self.conn, ['Lib'], q='beach')
        self.assertEqual([(a['name'], a['gallery_name']) for a in found], [('Beach', 'Jane Doe')])
        self.assertEqual(self.names(q='jane'), ['Jane Doe'])

    def test_same_name_is_the_same_gallery_and_one_gallery_per_album(self):
        a = images.gallery_add(self.conn, [self.f['Beach']], name='Jane Doe')
        b = images.gallery_add(self.conn, [self.f['Studio']], name='jane doe')
        self.assertEqual(a['id'], b['id'])
        c = images.gallery_add(self.conn, [self.f['Beach']], name='Other')         # moved: out of Jane Doe
        self.assertEqual(self.names(gallery=a['id']), ['Studio'])
        self.assertEqual(self.names(gallery=c['id']), ['Beach'])

    def test_remove_rename_delete_and_empty_ones_go(self):
        g = images.gallery_add(self.conn, [self.f['Beach'], self.f['Studio']], name='Jane')
        self.assertEqual(images.gallery_remove(self.conn, [self.f['Beach']]), 1)
        self.assertIn('Beach', self.names())
        images.gallery_rename(self.conn, g['id'], 'Jane Doe')
        self.assertEqual(images.galleries(self.conn), [{'id': g['id'], 'name': 'Jane Doe', 'albums': 1}])
        images.gallery_add(self.conn, [self.f['Zoo']], name='Other')
        with self.assertRaises(ValueError):
            images.gallery_rename(self.conn, g['id'], 'other')                     # that name is taken
        self.assertEqual(images.gallery_delete(self.conn, g['id']), 1)
        self.assertIn('Studio', self.names())
        images.gallery_remove(self.conn, [self.f['Zoo']])                          # Other is empty now: gone
        self.assertEqual(images.galleries(self.conn), [])

    def test_the_jump_letters_skip_galleries(self):
        images.gallery_add(self.conn, [self.f['Zoo']], name='Zed')
        d = images.listing(self.conn, ['Lib'])
        self.assertEqual([a['name'] for a in d['albums']], ['Zed', 'Beach', 'Garden', 'Studio'])
        self.assertEqual(d['letters'][0], {'letter': 'B', 'index': 1})

    def test_a_gallery_cover_of_your_own(self):
        g = images.gallery_add(self.conn, [self.f['Beach'], self.f['Studio']], name='Jane Doe')
        card = lambda: images.albums(self.conn, ['Lib'])[0]
        first = card()['cover_id']                                       # its first album's (Beach)
        studio = [i['id'] for i in images.album_images(self.conn, self.f['Studio'])]
        images.gallery_set_cover(self.conn, g['id'], studio[1])
        self.assertEqual((card()['cover_id'], card()['cover_set']), (studio[1], True))
        self.assertEqual(images.gallery_of(self.conn, self.f['Studio'])['cover_id'], studio[1])
        zoo = images.album_images(self.conn, self.f['Zoo'])[0]['id']
        with self.assertRaises(ValueError):                              # not one of its albums' photos
            images.gallery_set_cover(self.conn, g['id'], zoo)
        images.gallery_remove(self.conn, [self.f['Studio']])             # its album left: back to the first album's
        self.assertEqual((card()['cover_id'], card()['cover_set']), (first, False))
        images.gallery_add(self.conn, [self.f['Studio']], gallery_id=g['id'])
        self.assertEqual(card()['cover_id'], studio[1])                  # back in: yours again
        images.gallery_set_cover(self.conn, g['id'], None)
        self.assertEqual(card()['cover_id'], first)

    def test_a_folder_moved_on_disk_stays_in_its_gallery(self):
        g = images.gallery_add(self.conn, [self.f['Beach']], name='Jane Doe')
        new = os.path.join(self.root, 'Sorted', 'Beach')
        os.makedirs(os.path.dirname(new))
        os.rename(self.f['Beach'], new)
        walk = [os.path.join(d, x) for d, _, fs in os.walk(self.root) for x in fs]
        self.assertEqual(images.sync(self.conn, 'Lib', [self.root], walk)['moved'], 2)
        self.assertEqual([a['folder'] for a in images.albums(self.conn, ['Lib'], gallery=g['id'])], [new])


if __name__ == '__main__':
    unittest.main()
