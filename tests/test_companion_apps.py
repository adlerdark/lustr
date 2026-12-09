"""
Settings -> Other apps: addresses are cleaned up, saved per app, and a blank one forgets the app.

    docker exec -w /app lustr python3 -m unittest tests.test_companion_apps -v
"""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import companion_apps as ca                           # noqa: E402


def _conn():
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)')
    return c


class Normalize(unittest.TestCase):
    def test_cleanup(self):
        self.assertEqual(ca.normalize_url('192.168.1.10:8484/'), 'http://192.168.1.10:8484')
        self.assertEqual(ca.normalize_url('  https://xcode.example.lan/ '), 'https://xcode.example.lan')
        self.assertEqual(ca.normalize_url('http://host:8282/sub/'), 'http://host:8282/sub')
        self.assertEqual(ca.normalize_url(''), '')
        self.assertEqual(ca.normalize_url(None), '')

    def test_refused(self):
        for bad in ('ftp://host', 'http://', 'http://host:99999', 'http://my host:8282', 'javascript://x'):
            with self.assertRaises(ValueError, msg=bad):
                ca.normalize_url(bad)


class SaveLoad(unittest.TestCase):
    def test_round_trip(self):
        c = _conn()
        self.assertEqual(ca.get(c), {})
        ca.save(c, {'xcode': {'url': 'server:8484'}, 'dlp-ui': {'url': ''}})
        self.assertEqual(ca.get(c), {'xcode': {'url': 'http://server:8484'}})
        listing = {a['id']: a for a in ca.listing(c)}
        self.assertEqual(set(listing), {'gallery-get', 'dlp-ui', 'xcode'})
        self.assertEqual(listing['xcode']['url'], 'http://server:8484')
        self.assertEqual(listing['dlp-ui']['url'], '')
        self.assertTrue(all(a['repo'].startswith('https://github.com/adlerdark/') for a in listing.values()))
        ca.save(c, {'xcode': {'url': ''}})                # blank: forgotten
        self.assertEqual(ca.get(c), {})

    def test_unknown_app_and_bad_address_refused(self):
        c = _conn()
        ca.save(c, {'xcode': {'url': 'http://a:1'}})
        with self.assertRaises(ValueError):
            ca.save(c, {'nope': {'url': 'http://a:1'}})
        with self.assertRaises(ValueError):
            ca.save(c, {'xcode': {'url': 'ftp://a'}})
        self.assertEqual(ca.get(c), {'xcode': {'url': 'http://a:1'}})   # nothing changed


if __name__ == '__main__':
    unittest.main()
