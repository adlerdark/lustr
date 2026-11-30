"""
Settings -> File Cleanup: host paths, marking duplicates / moves, the scripts, and scans finishing the job
(a moved file keeps its video, a deleted duplicate leaves its video; neither is flagged in File Changes).

    docker exec -w /app lustr python3 -m unittest tests.test_file_plans -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_DATA = tempfile.mkdtemp(prefix='lustr-test-')
os.environ['LUSTR_DATA_DIR'] = _DATA                 # before config is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import file_plans                                     # noqa: E402
import host_paths                                     # noqa: E402
import model                                          # noqa: E402


def _video(path, seconds=2):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=size=320x180:rate=10:duration={seconds}',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', path], check=True, capture_output=True)
    t = os.path.getmtime(path) - 3600                 # older than WRITING_SECONDS: finished
    os.utime(path, (t, t))


class HostPaths(unittest.TestCase):
    MAPS = [{'container': '/media', 'host': '/mnt/videos'}, {'container': '/media/big', 'host': '/srv/big'},
            {'container': '/app/data', 'host': '/home/me/lustr/data'}]

    def test_longest_prefix_wins(self):
        self.assertEqual(host_paths.to_host('/media/a/b.mkv', self.MAPS), '/mnt/videos/a/b.mkv')
        self.assertEqual(host_paths.to_host('/media/big/x.mp4', self.MAPS), '/srv/big/x.mp4')
        self.assertEqual(host_paths.to_host('/media/bigger/x.mp4', self.MAPS), '/mnt/videos/bigger/x.mp4')
        self.assertEqual(host_paths.to_host('/media', self.MAPS), '/mnt/videos')
        self.assertIsNone(host_paths.to_host('/media0/x.mp4', self.MAPS))

    def test_mountinfo(self):
        text = ('250 97 0:46 / / rw - overlay overlay rw\n'
                '260 250 0:59 / /media0 ro - nfs4 10.0.0.9:/export/videos rw\n'
                '261 250 8:2 /home/me/my\\040videos /media rw - ext4 /dev/sda2 rw\n'
                '262 250 0:5 / /proc rw - proc proc rw\n'
                '263 250 8:2 /var/lib/docker/x/hosts /etc/hosts rw - ext4 /dev/sda2 rw\n')
        got = {m['container']: m['hint'] for m in host_paths.parse_mountinfo(text)}
        self.assertEqual(set(got), {'/media0', '/media'})
        self.assertEqual(got['/media'], '/home/me/my videos')
        self.assertIn('10.0.0.9:/export/videos', got['/media0'])

    def test_save_checks(self):
        c = model.LibraryModel().db.get_connection()
        with self.assertRaises(ValueError):
            host_paths.save(c, [{'container': '/media', 'host': 'relative'}])
        with self.assertRaises(ValueError):
            host_paths.save(c, [{'container': '/media', 'host': '/a'}, {'container': '/media/', 'host': '/b'}])
        self.assertEqual(host_paths.save(c, [{'container': '/media/', 'host': '/mnt/v/'}, {'container': '', 'host': ''}]),
                         [{'container': '/media', 'host': '/mnt/v'}])


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.a = tempfile.mkdtemp(prefix='lustr-a-')
        self.b = tempfile.mkdtemp(prefix='lustr-b-')
        self.m = model.LibraryModel()
        self.m.libraries = {'A': [self.a], 'B': [self.b]}
        self.m.db.save_libraries(self.m.libraries)
        self.m.fill_missing_metadata = lambda paths: None
        self.c = self.m.db.get_connection()
        self.addCleanup(self.c.rollback)
        for t in ('file_versions', 'videos', 'images', 'media_kind', 'file_changes', 'file_plans'):
            try:
                self.c.execute(f'DELETE FROM {t}')
            except Exception:
                pass
        self.c.commit()
        # the test's folders are the same inside and out
        self.maps = host_paths.save(self.c, [{'container': '/tmp', 'host': '/tmp'}, {'container': _DATA, 'host': _DATA}])
        import db_maintenance
        self.roots = db_maintenance.roots_from(self.m.libraries)

    def tearDown(self):
        shutil.rmtree(self.a, ignore_errors=True)
        shutil.rmtree(self.b, ignore_errors=True)

    def _vid(self, path):
        r = self.c.execute('SELECT video_id FROM file_versions WHERE path = ? AND deleted_at IS NULL', (path,)).fetchone()
        return r[0] if r else None

    def _merged_pair(self):
        """Two copies of one video in library A, joined into one video."""
        one, two = os.path.join(self.a, 'Show.mp4'), os.path.join(self.a, 'sub', 'Show.mp4')
        _video(one)
        _video(two)
        self.m.scan_library(fast=True, library='A')
        if self._vid(one) != self._vid(two):          # not joined by the scan: join them by hand
            self.c.execute('UPDATE file_versions SET video_id = ? WHERE path = ?', (self._vid(one), two))
        self.c.execute('UPDATE file_versions SET is_preferred = (path = ?) WHERE video_id = ?', (one, self._vid(one)))
        self.c.commit()
        self.c.execute("UPDATE videos SET title = 'Kept title' WHERE video_id = ?", (self._vid(one),))
        self.c.commit()
        return one, two

    def _run(self, action, *args):
        res = file_plans.write_script(self.c, action, self.roots, self.maps, _DATA, 'test')
        p = subprocess.run(['bash', res['path'], *args], capture_output=True, text=True)
        return res, p

    def test_log_writable_for_any_user(self):
        one, two = self._merged_pair()
        file_plans.mark_delete(self.c, [two])
        res = file_plans.write_script(self.c, 'delete', self.roots, self.maps, _DATA, 'test')
        log = res['path'][:-3] + '.log'
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o666)     # lustr runs as root; the script's user must append
        self.assertIn('logging to $ALT instead', open(res['path'], encoding='utf-8').read())

    def test_mark_delete_rules(self):
        one, two = self._merged_pair()
        with self.assertRaises(ValueError):             # the primary file
            file_plans.mark_delete(self.c, [one])
        with self.assertRaises(ValueError):             # all of them
            file_plans.mark_delete(self.c, [one, two])
        self.assertEqual(file_plans.mark_delete(self.c, [two]), 1)
        got = file_plans.merged(self.c, self.roots, self.maps)
        self.assertEqual(got['total'], 1)
        f = {x['path']: x for x in got['items'][0]['files']}
        self.assertEqual(f[two]['mark'], 'delete')
        self.assertEqual(f[two]['host_path'], two)

    def test_delete_script_and_rescan(self):
        one, two = self._merged_pair()
        vid = self._vid(one)
        with open(os.path.join(self.a, 'sub', 'Show.srt'), 'w') as f:
            f.write('1\n')
        file_plans.mark_delete(self.c, [two])
        pv = file_plans.preview(self.c, 'delete', self.roots, self.maps, _DATA)
        self.assertEqual(pv['problems'], [])
        self.assertEqual(len(pv['items'][0]['sidecars']), 1)
        res, p = self._run('delete', '--dry-run')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('WOULD DELETE', p.stdout)
        self.assertTrue(os.path.exists(two))
        self.assertTrue(os.path.exists(res['log_host']))
        self.assertEqual(len(file_plans.plans(self.c, 'delete')), 1)          # writing a script changes no marks
        res, p = self._run('delete')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(os.path.exists(two))
        self.assertFalse(os.path.exists(os.path.join(self.a, 'sub', 'Show.srt')))
        self.m.scan_library(fast=True, library='A')
        self.assertIsNone(self.c.execute('SELECT 1 FROM file_versions WHERE path = ?', (two,)).fetchone())
        self.assertEqual(self._vid(one), vid)
        self.assertEqual(self.c.execute('SELECT title FROM videos WHERE video_id = ?', (vid,)).fetchone()[0], 'Kept title')
        self.assertEqual(file_plans.plans(self.c), [])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM file_changes WHERE filepath = ? OR flag_type != 'new'",
                                        (two,)).fetchone()[0], 0)

    def test_changed_file_is_left_alone(self):
        one, two = self._merged_pair()
        file_plans.mark_delete(self.c, [two])
        with open(two, 'ab') as f:
            f.write(b'x' * 10)
        res, p = self._run('delete')
        self.assertTrue(os.path.exists(two))
        self.assertIn('SKIP', p.stdout)

    def test_move_to_other_library_keeps_video(self):
        src = os.path.join(self.a, "Bob's movie (2001) é.mp4")
        _video(src)
        self.m.scan_library(fast=True, library='A')
        vid = self._vid(src)
        self.c.execute("UPDATE videos SET title = 'Kept title' WHERE video_id = ?", (vid,))
        self.c.commit()
        file_plans.mark_move(self.c, [src])
        self.assertEqual(file_plans.moves(self.c, self.roots, self.maps)[0]['status'], 'no_target')
        with self.assertRaises(ValueError):
            file_plans.set_target(self.c, [src], '/etc', self.roots)
        target = os.path.join(self.b, 'new folder')
        file_plans.set_target(self.c, [src], target, self.roots)
        mv = file_plans.moves(self.c, self.roots, self.maps)[0]
        self.assertEqual((mv['status'], mv['target_library']), ('ready', 'B'))
        self.assertEqual(file_plans.affected_folders(self.c, self.roots, 'move'),     # target not made yet
                         [{'library': 'A', 'folder': self.a}])
        res, p = self._run('move')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        dst = os.path.join(target, os.path.basename(src))
        self.assertTrue(os.path.exists(dst))
        self.assertFalse(os.path.exists(src))
        self.m.scan_library(fast=True, library='B')        # only the target is rescanned
        self.assertEqual(self._vid(dst), vid)
        self.assertEqual(self.c.execute('SELECT library FROM file_versions WHERE path = ?', (dst,)).fetchone()[0], 'B')
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)
        self.assertEqual(self.c.execute('SELECT title FROM videos WHERE video_id = ?', (vid,)).fetchone()[0], 'Kept title')
        self.m.scan_library(fast=True, library='A')
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM file_changes').fetchone()[0], 0)
        self.assertEqual(file_plans.plans(self.c), [])

    def test_move_never_overwrites(self):
        src = os.path.join(self.a, 'clip.mp4')
        _video(src)
        _video(os.path.join(self.b, 'clip.mp4'), seconds=3)
        self.m.scan_library(fast=True)
        file_plans.mark_move(self.c, [src], self.b)
        self.assertEqual(file_plans.moves(self.c, self.roots, self.maps)[0]['status'], 'target_exists')
        with self.assertRaises(ValueError):            # nothing left to do
            self._run('move')

    def test_move_found_by_earlier_scan(self):
        """The target was scanned (as a new video) before the source: it goes back to the marked file's video."""
        src = os.path.join(self.a, 'late.mp4')
        _video(src)
        self.m.scan_library(fast=True, library='A')
        vid = self._vid(src)
        dst = os.path.join(self.b, 'late.mp4')
        shutil.move(src, dst)
        self.m.scan_library(fast=True, library='B')     # before it was marked: a video of its own
        self.assertNotEqual(self._vid(dst), vid)
        file_plans.mark_move(self.c, [src], self.b)     # the old row is still live (library A not rescanned)
        self.m.scan_library(fast=True, library='A')
        self.assertEqual(self._vid(dst), vid)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)

    def test_moved_copy_stays_in_its_merged_video(self):
        one, two = self._merged_pair()                  # A/Show.mp4 (primary), A/sub/Show.mp4
        vid = self._vid(one)
        file_plans.mark_move(self.c, [two], os.path.join(self.b, 'copies'))
        os.makedirs(os.path.join(self.b, 'copies'))
        res, p = self._run('move')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        dst = os.path.join(self.b, 'copies', 'Show.mp4')
        self.m.scan_library(fast=True, library='B', folder=os.path.join(self.b, 'copies'))
        self.assertEqual(self._vid(dst), vid)            # still one video with both files
        self.assertEqual(self._vid(one), vid)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)
        self.assertEqual(self.c.execute('SELECT is_preferred FROM file_versions WHERE path = ?', (one,)).fetchone()[0], 1)
        self.assertEqual(self.c.execute('SELECT library FROM videos WHERE video_id = ?', (vid,)).fetchone()[0], 'A')
        self.assertEqual(file_plans.merged(self.c, self.roots, self.maps)['total'], 1)

    def test_multipart_is_not_a_merge(self):
        cd1, cd2 = os.path.join(self.a, 'Film cd1.mp4'), os.path.join(self.a, 'Film cd2.mp4')
        _video(cd1)
        _video(cd2)
        self.m.scan_library(fast=True, library='A')
        vid = self._vid(cd1)
        self.c.execute('UPDATE file_versions SET video_id = ? WHERE path = ?', (vid, cd2))
        self.c.execute('DELETE FROM videos WHERE video_id NOT IN (SELECT video_id FROM file_versions)')
        self.c.commit()
        import video_parts
        video_parts.set_order(self.c, vid, [cd1, cd2])
        self.assertEqual(file_plans.merged(self.c, self.roots, self.maps)['total'], 0)     # just one video in two parts
        copy = os.path.join(self.a, 'Film.mkv')                                           # ...plus a merged copy
        _video(copy)
        self.m.scan_library(fast=True, library='A')
        self.c.execute('UPDATE file_versions SET video_id = ?, is_preferred = 0 WHERE path = ?', (vid, copy))
        self.c.execute('DELETE FROM videos WHERE video_id NOT IN (SELECT video_id FROM file_versions)')
        self.c.commit()
        got = file_plans.merged(self.c, self.roots, self.maps)
        self.assertEqual(got['total'], 1)
        self.assertEqual(len(got['items'][0]['files']), 3)
        with self.assertRaises(ValueError):
            file_plans.mark_delete(self.c, [cd2])                                           # a part
        self.assertEqual(file_plans.mark_delete(self.c, [copy]), 1)                         # the copy

    def test_rescan_only_the_touched_folders(self):
        one, two = self._merged_pair()                  # A/Show.mp4 (primary), A/sub/Show.mp4
        other = os.path.join(self.a, 'elsewhere', 'other.mp4')
        _video(other)
        self.m.scan_library(fast=True, library='A')
        file_plans.mark_delete(self.c, [two])
        sub = os.path.join(self.a, 'sub')
        self.assertEqual(file_plans.affected_folders(self.c, self.roots, 'delete'), [{'library': 'A', 'folder': sub}])
        self._run('delete')
        os.remove(other)                                # gone too, but not in a rescanned folder
        self.m.scan_library(fast=True, library='A', folder=sub)
        self.assertIsNone(self.c.execute('SELECT 1 FROM file_versions WHERE path = ?', (two,)).fetchone())
        self.assertIsNotNone(self._vid(other))          # untouched: its folder wasn't scanned

    def test_script_quoting(self):
        items = [{'host_path': "/m/it's $HOME `x` \"q\".mkv", 'size': 5, 'target_host': '/t/a b', 'sidecars': []}]
        text = file_plans.build_script('move', items, '/d/x.log', 'v')
        p = subprocess.run(['bash', '-n'], input=text, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("'/m/it'\"'\"'s $HOME `x` \"q\".mkv'", text)


if __name__ == '__main__':
    unittest.main()
