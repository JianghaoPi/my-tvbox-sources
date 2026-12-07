#!/usr/bin/env python3
"""Offline regression checks for CNB resource closure, caching and publication."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mirror

BASE = 'https://cnb.cool/group/repo/-/git/raw/main/output'
RAW = 'https://raw.githubusercontent.com/owner/repo/main/'


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name)
        self.routes = {}
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        body = self.routes[url]
        if isinstance(body, Exception):
            raise body
        return body, url

    def run_mirror(self, doc):
        return mirror.Mirror(self.output, BASE, self.fetch).run(doc)

    def read(self, report, url):
        return (self.output / report['resources'][url]['path']).read_bytes()

    def test_proxy_cdn_relative_import_cycles_and_query_values(self):
        self.routes = {
            RAW+'lib/main.js': b'import "./child.js"; const query="?path=../untouched";',
            RAW+'lib/child.js': b'import "./main.js"; export const url="https://video.test/live.m3u8";',
        }
        obj = {'sites': [{'api': 'https://ghproxy.net/'+RAW+'lib/main.js'}],
               'nested': {'file': 'https://cdn.jsdelivr.net/gh/owner/repo@main/lib/child.js'},
               'rules': [{'hosts': ['raw.githubusercontent.com']}],
               'dynamic': 'https://api.github.com/repos/owner/repo/releases/latest'}
        report = self.run_mirror({'aggregate.json': obj})
        actual = json.loads((self.output/'aggregate.json').read_text())
        self.assertTrue(actual['sites'][0]['api'].startswith(BASE+'/mirror/'))
        self.assertEqual(actual['rules'], obj['rules'])
        self.assertEqual(actual['dynamic'], obj['dynamic'])
        main = self.read(report, RAW+'lib/main.js').decode()
        child = self.read(report, RAW+'lib/child.js').decode()
        self.assertIn(BASE+'/'+report['resources'][RAW+'lib/child.js']['path'], main)
        self.assertIn(BASE+'/'+report['resources'][RAW+'lib/main.js']['path'], child)
        self.assertIn('?path=../untouched', main)
        self.assertIn('https://video.test/live.m3u8', child)
        self.assertEqual(set(self.calls), set(self.routes))

    def test_md5_preserved_and_changed_jar_cannot_reuse_stale_cache(self):
        jar = b'PK\x03\x04test archive bytes'
        md5 = hashlib.md5(jar).hexdigest()
        self.routes[RAW+'spider.jar'] = jar
        obj = {'spider': RAW+'spider.jar;md5;'+md5, 'sites': [{'api': 'csp_Test'}]}
        report = self.run_mirror({'aggregate.json': obj})
        self.assertEqual(self.read(report, RAW+'spider.jar'), jar)
        original = (self.output/'aggregate.json').read_bytes()
        self.assertIn(';md5;'+md5, original.decode())
        self.routes[RAW+'spider.jar'] = OSError('upstream offline')
        cached = self.run_mirror({'aggregate.json': json.loads(original)})
        self.assertEqual(cached['summary']['cached'], 1)
        self.assertEqual((self.output/'aggregate.json').read_bytes(), original)
        obj['spider'] = RAW+'spider.jar;md5;'+'0'*32
        with self.assertRaisesRegex(ValueError, 'MD5'):
            self.run_mirror({'aggregate.json': obj})
        self.assertEqual((self.output/'aggregate.json').read_bytes(), original)

    def test_required_failure_does_not_replace_previous_config(self):
        (self.output/'aggregate.json').write_text('previous configuration')
        with self.assertRaisesRegex(ValueError, 'startup dependency'):
            self.run_mirror({'aggregate.json': {'spider': RAW+'missing.jar'}})
        self.assertEqual((self.output/'aggregate.json').read_text(), 'previous configuration')
        self.assertFalse((self.output/'mirror_manifest.json').exists())

    def test_changed_dependency_invalidates_parent_but_retains_old_files(self):
        self.routes = {RAW+'a.js': b'import "./b.js"', RAW+'b.js': b'export const n=1'}
        doc = {'aggregate.json': {'sites': [{'api': RAW+'a.js'}]}}
        before = self.run_mirror(doc)
        again = self.run_mirror({'aggregate.json': json.loads((self.output/'aggregate.json').read_text())})
        self.assertEqual(before['resources'], again['resources'])
        old_parent = before['resources'][RAW+'a.js']['path']
        self.routes[RAW+'b.js'] = b'export const n=2'
        after = self.run_mirror(doc)
        self.assertNotEqual(old_parent, after['resources'][RAW+'a.js']['path'])
        self.assertTrue((self.output/old_parent).exists())

    def test_optional_failure_is_reported_without_breaking_other_sites(self):
        self.routes = {RAW+'good.js': b'export const ok=1'}
        doc = {'aggregate.json': {'sites': [{'api': RAW+'good.js'}, {'api': RAW+'missing.js'}]}}
        report = self.run_mirror(doc)
        self.assertIn(RAW+'missing.js', report['failures'])
        self.assertIn(RAW+'missing.js', report['remaining_config_urls']['aggregate.json'])
        result = json.loads((self.output/'aggregate.json').read_text())
        self.assertTrue(result['sites'][0]['api'].startswith(BASE))
        self.assertEqual(len(result['sites']), 2)

    def test_github_run_does_not_touch_outputs(self):
        with patch.dict(mirror.os.environ, {'CNB': 'false'}), patch('sys.argv', ['mirror.py']), \
                patch.object(mirror.Mirror, 'run', side_effect=AssertionError('must not run')):
            self.assertEqual(mirror.main(), 0)

    def test_download_rejects_html_and_oversized_resource(self):
        class Response:
            url = RAW+'bad.js'
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def raise_for_status(self): pass
            def iter_content(self, _): yield self.body
        response = Response()
        response.body = b'<html>not javascript</html>'
        with patch.object(mirror.requests, 'get', return_value=response):
            with self.assertRaisesRegex(ValueError, 'HTML'):
                mirror.download(response.url)
            response.body = b'0123456789'
            with patch.object(mirror, 'MAX_BYTES', 5), self.assertRaisesRegex(ValueError, 'limit'):
                mirror.download(response.url)

    def test_playlist_separators_and_hls_origin_are_preserved(self):
        self.routes = {RAW+'a.txt': b'channel,http://stream.test/a.m3u8',
                       RAW+'b.txt': b'channel,http://stream.test/b.m3u8'}
        value = 'name,http://stream.test/c.m3u8#'+RAW+'a.txt#'+RAW+'b.txt'
        docs = {'aggregate.json': {'sites': [{'api': 'csp_LocalFile'}]},
                'live.txt': value, 'live.json': {'epg': RAW+'a.txt,'+RAW+'b.txt'}}
        report = self.run_mirror(docs)
        first = BASE+'/'+report['resources'][RAW+'a.txt']['path']
        second = BASE+'/'+report['resources'][RAW+'b.txt']['path']
        self.assertEqual((self.output/'live.txt').read_text(), 'name,http://stream.test/c.m3u8#'+first+'#'+second)
        self.assertEqual(json.loads((self.output/'live.json').read_text())['epg'], first+','+second)
        hls = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\npart001.ts\n'
        adjusted = mirror.prepare_text(hls, RAW+'live/test.m3u8')
        self.assertIn('URI="'+RAW+'live/key.bin"', adjusted)
        self.assertIn(RAW+'live/part001.ts', adjusted)

    def test_script_examples_are_not_treated_as_module_imports(self):
        text = 'const example="./lib/not-an-import.js"; import {x} from "./core.js";'
        _, refs = mirror.references(text, RAW+'main.js')
        self.assertEqual([x[2] for x in refs], [RAW+'core.js'])
        self.assertIsNone(mirror.canonical('https://api.test/?url='+RAW+'a.js'))
        regex = r'const pattern=/https?:\/\/[^/]+/;'
        self.assertEqual(mirror.references(regex, RAW+'main.js')[0], regex)

    def test_cached_module_requires_intact_transitive_files(self):
        self.routes = {RAW+'a.js': b'import "./b.js"', RAW+'b.js': b'export const x=1'}
        doc = {'aggregate.json': {'sites': [{'api': RAW+'a.js'}]}}
        first = self.run_mirror(doc)
        self.routes = {u: OSError('offline') for u in self.routes}
        result = self.run_mirror(doc)
        self.assertEqual(result['summary']['cached'], 2)
        (self.output/first['resources'][RAW+'b.js']['path']).write_text('corrupted')
        with self.assertRaisesRegex(ValueError, 'startup dependency'):
            self.run_mirror(doc)


if __name__ == '__main__':
    unittest.main()
