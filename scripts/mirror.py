#!/usr/bin/env python3
"""Publish GitHub-hosted static TVBox dependencies alongside CNB configurations.

Never executes downloaded code. Immutable paths include the dependency closure so
old cached configurations keep working and cycles between text modules are safe.
Run after update.py and live.py, before committing/publishing output/.
"""
import argparse
import hashlib
import io
import json
import os
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import requests

from update import CONFIG_UA, CST, delivery_base, log, resolve_repo

VERSION = 1
STATIC = {'.jar', '.js', '.mjs', '.cjs', '.py', '.json', '.txt', '.m3u', '.m3u8',
          '.xml', '.css', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico'}
TEXT = {'.js', '.mjs', '.cjs', '.py', '.json', '.txt', '.m3u', '.m3u8', '.xml', '.css', '.svg'}
URL = re.compile(r'https?://(?:(?![,#]https?://)[^\s\x00-\x20"\'<>`\\|{};])+')
RELATIVE = re.compile(r'''(["'])(\.{1,2}/[^\s"'<>`\\]+)\1''')
IMPORT = re.compile(r'''\b(?:import|export)\s+(?:[^;]*?\bfrom\s+)?["'](\.{1,2}/[^\s"']+)["']|\b(?:require|import)\(\s*["'](\.{1,2}/[^\s"']+)["']''')
MAX_BYTES = 32 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
MAX_FILES = 500
MAX_DEPTH = 6


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(url):
    """Unwrap raw mirrors/CDNs; do not turn repository web pages into downloads."""
    url = url.rstrip('.,)]')
    # Common proxy spellings include /https://raw..., /https:/raw..., /raw...
    original = urlsplit(url)
    nested = re.search(r'(?:raw\.githubusercontent\.com|raw\.github\.com)/', original.path)
    if nested:
        url = 'https://raw.githubusercontent.com/' + original.path[nested.end():]
        if original.query:
            url += '?' + original.query
    p = urlsplit(url)
    host, path = (p.hostname or '').lower(), p.path
    if host == 'github.com':
        parts = path.strip('/').split('/')
        if len(parts) < 5 or parts[2] not in ('raw', 'blob'):
            return None
        url = 'https://raw.githubusercontent.com/' + '/'.join(parts[:2] + parts[3:])
        if p.query:
            url += '?' + p.query
        p = urlsplit(url)
        host, path = p.hostname, p.path
    if host.endswith('jsdelivr.net') and path.startswith('/gh/'):
        match = re.match(r'/gh/([^/]+)/([^/@]+)@([^/]+)/(.+)', path)
        if not match:
            return None
        owner, repo, ref, file = match.groups()
        p = urlsplit(f'https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{file}')
        host, path = p.hostname, p.path
    if host not in ('raw.githubusercontent.com', 'raw.github.com') and not host.endswith('.github.io'):
        return None
    if p.username or p.password or p.port:
        return None
    path = quote(unquote(path), safe='/@:+,~!$&()*=-._')
    return urlunsplit(('https', host, path, p.query, ''))


def extension(url):
    return Path(unquote(urlsplit(url).path)).suffix.lower()


def github_reference(value):
    return any(s in value.lower() for s in ('github.com', 'githubusercontent.com',
                                           'github.io', 'jsdelivr.net/gh/'))


def references(text, base=None):
    """Return spans and canonical URLs, including static relative module imports."""
    found = []
    for match in URL.finditer(text):
        raw = match.group().rstrip('.,)]').split('#', 1)[0]
        target = canonical(raw)
        if target and extension(target) in STATIC:
            found.append((match.start(), match.start() + len(raw), target))
    if base:
        pattern = IMPORT if extension(base) in {'.js', '.mjs', '.cjs', '.py'} else RELATIVE
        for match in pattern.finditer(text):
            group = 2 if pattern is RELATIVE or match.group(1) is None else 1
            target = canonical(urljoin(base, match.group(group)))
            if target and extension(target) in STATIC:
                found.append((match.start(group), match.end(group), target))
    return text, sorted(found)


def map_strings(value, fn):
    if isinstance(value, dict):
        return {k: map_strings(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [map_strings(v, fn) for v in value]
    return fn(value) if isinstance(value, str) else value


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def atomic_write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_bytes(body)
    temp.replace(path)


def prepare_text(text, url):
    """HLS relative segments must retain their origin after playlist relocation."""
    if extension(url) == '.json':
        try:
            # Decode escaped URLs as JSON, never unescape slashes in JS regexes.
            return json.dumps(json.loads(text), ensure_ascii=False, indent=1)
        except ValueError:
            return text
    if extension(url) != '.m3u8':
        return text
    lines = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith('#'):
            line = line.replace(stripped, urljoin(url, stripped), 1)
        else:
            line = re.sub(r'URI="([^"\n]+)"', lambda m: 'URI="'+urljoin(url, m.group(1))+'"', line)
        lines.append(line)
    return ''.join(lines)


def download(url):
    start = time.monotonic()
    for attempt in range(2):
        try:
            with requests.get(url, headers={'User-Agent': CONFIG_UA}, timeout=(10, 25), stream=True) as r:
                r.raise_for_status()
                body = bytearray()
                for chunk in r.iter_content(65536):
                    body.extend(chunk)
                    if len(body) > MAX_BYTES or time.monotonic() - start > 60:
                        raise ValueError('resource size/time limit exceeded')
                if not body or bytes(body).lstrip().lower().startswith((b'<!doctype html', b'<html')):
                    raise ValueError('empty response or HTML instead of resource')
                if extension(url) == '.jar':
                    # Check archive directory after a complete download; declared
                    # MD5 is checked against all bytes before publishing configs.
                    with zipfile.ZipFile(io.BytesIO(body)) as archive:
                        if not archive.namelist():
                            raise ValueError('empty JAR archive')
                return bytes(body), r.url
        except (requests.RequestException, ValueError, zipfile.BadZipFile) as exc:
            if attempt or isinstance(exc, (ValueError, zipfile.BadZipFile)):
                raise ValueError(str(exc)) from exc
    raise AssertionError('unreachable')


class Mirror:
    def __init__(self, output, base, fetch=download):
        self.output, self.base, self.fetch = Path(output), base.rstrip('/'), fetch
        self.nodes, self.errors = {}, {}
        self.previous, self.artifacts, self.reverse = {}, {}, {}
        manifest = self.output / 'mirror_manifest.json'
        if manifest.exists():
            data = json.loads(manifest.read_text())
            if data.get('base') == self.base:
                self.previous = data.get('resources', {})
                self.artifacts = data.get('artifacts', {})
                self.reverse = data.get('url_aliases', {})
        self.reverse.update({self.base + '/' + v['path']: k for k, v in self.previous.items()})

    def restore(self, text):
        # Cached source snapshots may already point at last run's mirror.
        for delivered, original in self.reverse.items():
            text = text.replace(delivered, original)
        return text

    def cached(self, url):
        old = self.previous.get(url)
        if not old:
            return None
        def valid(path, seen):
            if path in seen:
                return True
            seen.add(path)
            file = self.output / path
            record = self.artifacts.get(path, old if path == old['path'] else {})
            if not file.is_file() or digest(file.read_bytes()) != record.get('sha256'):
                return False
            return all(valid(dep, seen) for dep in record.get('dependencies', []))
        if valid(old['path'], set()):
            return {**old, 'cached': True}
        return None

    def collect(self, documents):
        pending = set()
        for obj in documents.values():
            for text in strings(obj):
                pending.update(ref[2] for ref in references(text)[1])
        total = 0
        for depth in range(MAX_DEPTH + 1):
            batch = sorted(pending - self.nodes.keys() - self.errors.keys())
            if not batch:
                break
            if len(self.nodes) + len(self.errors) + len(batch) > MAX_FILES:
                raise ValueError('mirror resource count limit exceeded')
            def get(url):
                try:
                    return url, self.fetch(url), None
                except Exception as exc:
                    return url, None, str(exc)
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(get, batch))
            pending = set()
            for url, result, error in results:
                if error:
                    self.errors[url] = error
                    old = self.cached(url)
                    if old:
                        self.nodes[url] = old
                    continue
                body, final_url = result
                total += len(body)
                if total > MAX_TOTAL:
                    raise ValueError('mirror total download limit exceeded')
                node = {'body': body, 'source_sha256': digest(body), 'bytes': len(body),
                        'md5': hashlib.md5(body).hexdigest(), 'cached': False,
                        'final_url': final_url, 'dependencies': []}
                if extension(url) in TEXT:
                    try:
                        text = body.decode('utf-8-sig')
                    except UnicodeDecodeError:
                        text = body.decode('gb18030')
                    text = prepare_text(text, final_url)
                    text, refs = references(text, final_url)
                    node.update(text=text, refs=refs, prepared_sha256=digest(text.encode()),
                                dependencies=sorted({r[2] for r in refs}))
                    pending.update(node['dependencies'])
                self.nodes[url] = node
            log(f'    CNB 资源深度 {depth}：累计 {len(self.nodes)} 文件 / {total // 1024} KiB')
        for url in pending - self.nodes.keys() - self.errors.keys():
            self.errors[url] = 'dependency depth limit exceeded'

    def assign_paths(self):
        def closure(url, visited):
            if url in visited:
                return
            node = self.nodes.get(url)
            visited[url] = (node['sha256'] if node['cached'] else
                            node.get('prepared_sha256', node['source_sha256'])) if node else 'missing'
            if node and not node['cached']:
                for dep in node['dependencies']:
                    closure(dep, visited)
        for url, node in self.nodes.items():
            if node['cached']:
                continue
            deps = {}
            closure(url, deps)
            identity = json.dumps([VERSION, self.base, url, sorted(deps.items())], ensure_ascii=False).encode()
            filename = quote(Path(unquote(urlsplit(url).path)).name, safe='.-_')
            # ASCII names also avoid double-encoding by different TVBox clients.
            if '%' in filename or len(filename) > 100:
                filename = 'resource' + extension(url)
            node['path'] = f'mirror/{digest(identity)[:24]}/{filename}'

    def rewrite(self, text, base=None):
        text, refs = references(text, base)
        for start, end, url in reversed(refs):
            if url in self.nodes:
                text = text[:start] + self.base + '/' + self.nodes[url]['path'] + text[end:]
            elif base and text[start:end].startswith(('./', '../')):
                # A failed relative dependency must still resolve to its original
                # location, never to a nonexistent sibling in the CNB mirror.
                text = text[:start] + url + text[end:]
        return text

    def check_startup(self, aggregate):
        """Required startup resources fail closed instead of publishing partial config."""
        first = (aggregate.get('sites') or [{}])[0]
        required = [aggregate.get('spider', ''), first.get('jar', ''),
                    first.get('api', ''), first.get('ext', '')]
        visited = set()
        def check(url):
            if url in visited:
                return
            visited.add(url)
            if url not in self.nodes:
                cached = self.cached(url)
                if cached:
                    self.nodes[url] = cached
                else:
                    raise ValueError(f'default startup dependency unavailable: {url}: {self.errors.get(url)}')
            for dep in self.nodes[url].get('dependencies', []):
                check(dep)
        for value in required:
            for text in strings(value):
                for _, _, url in references(text)[1]:
                    check(url)

    def validate_checksums(self, documents):
        for name, obj in documents.items():
            for text in strings(obj):
                if ';md5;' not in text:
                    continue
                address, expected = text.split(';md5;', 1)
                url = canonical(address)
                if url in self.nodes and re.fullmatch(r'[a-fA-F0-9]{32}', expected.strip()):
                    if self.nodes[url]['md5'] != expected.strip().lower():
                        raise ValueError(f'{name}: JAR MD5 does not match config: {url}')
                    self.nodes[url]['expected_md5'] = expected.strip().lower()

    def run(self, documents):
        documents = {k: map_strings(v, self.restore) for k, v in documents.items()}
        self.collect(documents)
        self.check_startup(documents.get('aggregate.json', {}))
        self.validate_checksums(documents)
        self.assign_paths()
        rewritten = {k: map_strings(v, self.rewrite) for k, v in documents.items()}
        for url, node in self.nodes.items():
            if node['cached']:
                continue
            body = self.rewrite(node['text'], node['final_url']).encode() if 'text' in node else node['body']
            if node.get('expected_md5') and hashlib.md5(body).hexdigest() != node['expected_md5']:
                raise ValueError(f'rewriting would invalidate declared MD5: {url}')
            node.update(sha256=digest(body), published_bytes=len(body))
            path = self.output / node['path']
            if path.exists() and digest(path.read_bytes()) != node['sha256']:
                raise ValueError(f'immutable resource changed; increment VERSION: {path}')
            atomic_write(path, body)
            self.artifacts[node['path']] = {'url': url, 'sha256': node['sha256'],
                                            'dependencies': [self.nodes[d]['path'] for d in node['dependencies'] if d in self.nodes]}
        self.reverse.update({self.base + '/' + n['path']: u for u, n in self.nodes.items()})
        # Retain metadata and files for old configs and transitive cached resources.
        resources = dict(self.previous)
        for url, node in self.nodes.items():
            resources[url] = {k: v for k, v in node.items() if k not in ('body', 'text', 'refs')}
        remaining = {}
        for name, obj in rewritten.items():
            values = sorted({m.group().rstrip('.,)]') for s in strings(obj) for m in URL.finditer(s)
                             if github_reference(m.group())})
            if values:
                remaining[name] = values
        nested = {}
        for url, node in self.nodes.items():
            if 'text' in node:
                values = sorted({m.group().rstrip('.,)]') for m in URL.finditer(self.rewrite(node['text'], node['final_url']))
                                 if github_reference(m.group())})
                if values:
                    nested[url] = values
        report = {'version': VERSION, 'base': self.base, 'updated_at': datetime.now(CST).isoformat(),
                  'summary': {'resources': len(self.nodes), 'cached': sum(n['cached'] for n in self.nodes.values()),
                              'failures': len(self.errors), 'documents': len(documents)},
                  'failures': self.errors, 'remaining_config_urls': remaining,
                  'remaining_text_urls': nested, 'resources': resources,
                  'artifacts': self.artifacts, 'url_aliases': self.reverse,
                  'scope': 'static URLs and quoted relative files; binary code and dynamically composed URLs are not rewritten; playback not tested'}
        for name, obj in rewritten.items():
            body = obj.encode() if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1).encode()
            atomic_write(self.output / name, body)
        atomic_write(self.output / 'mirror_manifest.json', (json.dumps(report, ensure_ascii=False, indent=1) + '\n').encode())
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent.parent / 'output')
    parser.add_argument('--base', help='Explicit delivery URL; enables isolated local validation')
    args = parser.parse_args()
    if os.environ.get('CNB') != 'true' and not args.base:
        log('GitHub 平台保留上游资源地址；CNB 才生成本地资源镜像')
        return 0
    base = args.base or delivery_base(resolve_repo({}))
    root = args.output
    names = {'aggregate.json', 'subscribe.json'}
    sub = json.loads((root / 'subscribe.json').read_text())
    for entry in sub.get('urls', []):
        url = entry.get('url', '')
        if url.startswith(base + '/'):
            name = url[len(base) + 1:]
            if '/' not in name and name.endswith('.json'):
                names.add(name)
    names.update(n for n in ('live.json', 'live.txt', 'live.m3u') if (root / n).exists())
    documents = {name: json.loads((root / name).read_text()) if name.endswith('.json') else (root / name).read_text()
                 for name in sorted(names)}
    log(f'CNB 资源镜像开始：{len(documents)} 份配置/直播清单')
    report = Mirror(root, base).run(documents)
    log(f"CNB 资源镜像完成：{report['summary']}；剩余引用见 output/mirror_manifest.json")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
