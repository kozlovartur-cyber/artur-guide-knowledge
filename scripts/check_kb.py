#!/usr/bin/env python3
"""Offline structural validation of the guide knowledge base.

Local dependency: python3 -m pip install -r scripts/requirements.txt

CI compares exact issue identities against the previous Git tree: old issues are
reported, new ones fail. A run without --baseline is strict. No URLs are fetched
except GitHub tree metadata for CI; no file is modified/deleted, and no scientific
or photo-rights verification is implied.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
import html
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

try:
    import yaml
except ImportError:
    sys.exit("Install PyYAML: python3 -m pip install -r scripts/requirements.txt")

IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.svg', '.bmp', '.tiff', '.tif', '.avif', '.ico'}
MAX_BYTES = 2 * 1024 * 1024
TOPICS = {'01_ABKHAZIA', '02_SOCHI', '03_LOCATIONS', '04_ROUTES', '05_GUIDE_SCRIPTS', '06_SOURCES', '07_MEDIA'}
SOURCE_TOPICS = {'01_ABKHAZIA', '02_SOCHI', '03_LOCATIONS', '04_ROUTES'}
CONTENT_TOPICS = SOURCE_TOPICS | {'05_GUIDE_SCRIPTS'}
METADATA_KEYS = {'region', 'district', 'era', 'category', 'coords', 'routes', 'updated', 'status'}
# Broad sanity envelopes (south, north, west, east), not legal boundaries or
# authoritative coordinates. They include the respective inland/mountain areas.
REGION_BOUNDS = {
    'Сочи': (43.30, 44.20, 39.05, 40.75),
    'Сириус': (43.35, 43.50, 39.85, 40.10),
    'Абхазия': (41.90, 43.80, 39.85, 42.40),
}
FRONT_START = re.compile(r'\A(?P<hidden><!--[ \t]*\r?\n)?---[ \t]*\r?\n')
FRONT_END = re.compile(r'^---[ \t]*\r?$', re.M)
MD_IMAGE_ALT = re.compile(r'(?<!\\)!\[((?:\\.|[^\]\\])*)\](?=\s*[\(\[])')
HTML_IMG = re.compile(r'<img\b[^>]*>', re.I | re.S)
HTML_ALT = re.compile(r'\s+alt\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.I | re.S)
RAW_ALT = re.compile(
    r'\.(?:jpg|jpeg|png|webp)$|panoramio|'
    r'^(?:(?:img|dscn?|pict?|pxl|photo|image|commons|imgp|screenshot)[_ .-]*[0-9][\w .-]*|'
    r'[a-f0-9]{16,}|[0-9]{5,}|[0-9]{8}[_-][0-9]{6}(?:[_-][\w.-]+)?)$',
    re.I,
)
SOURCE_HEADING = re.compile(r'^\s*(?:#{1,6}\s*|[-*]\s+)?(?:\*\*|__)?(?:основные |дополнительные |научные |нормативные |рекомендуемые )?(?:источники|литература|библиография|список литературы|первоисточник)(?:\b|[:*])', re.I | re.M)
EXTERNAL = re.compile(r'(?<![\w/])https?://[^\s<>\])]+', re.I)
HTML_LINK = re.compile(r'<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*["\']([^"\']+)["\']', re.I)
HTML_ANCHOR = re.compile(r'\b(?:id|name)\s*=\s*["\']([^"\']+)["\']', re.I)
LINK_START = re.compile(r'(?<!\\)\]\(\s*')
REF_DEF = re.compile(r'^\s{0,3}\[[^\]\n]+\]:\s*(?:<([^>]+)>|(\S+))', re.M)


def run_git(*args: str, root: Path) -> bytes:
    return subprocess.check_output(['git', *args], cwd=root)


def is_image(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in IMAGE_EXT


def is_readable(path: str) -> bool:
    return path.lower().endswith('.md') or (path.startswith('07_MEDIA/') and path.lower().endswith('.json'))


def github_tree_sizes(root: Path, ref: str):
    """Authenticated GitHub tree metadata: exact sizes without binary downloads."""
    tree = run_git('rev-parse', ref+'^{tree}', root=root).decode().strip()
    endpoint = os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')
    repository = os.environ['GITHUB_REPOSITORY']
    token = os.environ['GITHUB_TOKEN']
    request = Request(f'{endpoint}/repos/{repository}/git/trees/{tree}?recursive=1', headers={
        'Authorization': 'Bearer '+token, 'Accept': 'application/vnd.github+json',
        'User-Agent': 'artur-guide-knowledge-ci', 'X-GitHub-Api-Version': '2022-11-28',
    })
    with urlopen(request, timeout=60) as response:
        data = json.load(response)
    if data.get('truncated') or data.get('sha') != tree:
        raise RuntimeError('GitHub tree response incomplete or mismatched; size check stopped')
    return {entry['path']: (entry['sha'], entry['size']) for entry in data['tree'] if entry['type'] == 'blob'}


def verified_tree_metadata(root: Path, data: dict, ref: str):
    tree = run_git('rev-parse', ref+'^{tree}', root=root).decode().strip()
    if data.get('truncated') or data.get('sha') != tree:
        raise RuntimeError('GitHub tree response incomplete or mismatched; size check stopped')
    api = {entry['path']: (entry['sha'], entry['size']) for entry in data['tree'] if entry['type'] == 'blob'}
    raw = run_git('ls-tree', '-r', '-z', ref, root=root).decode()
    local = {}
    for row in raw.split('\0'):
        if not row:
            continue
        meta, name = row.split('\t', 1)
        _, kind, sha = meta.split()
        if kind == 'blob':
            local[name] = sha
    if set(api) != set(local) or any(api[p][0] != sha for p, sha in local.items()):
        raise RuntimeError('GitHub/Git tree paths or SHA differ; size check stopped')
    return api


def git_snapshot(root: Path, ref: str | None = None, api_sizes=False, local_tree_json: Path | None = None):
    """Return tracked path metadata and text, from worktree or immutable ref."""
    sizes, texts = {}, {}
    if ref is None:
        api = verified_tree_metadata(root, json.loads(local_tree_json.read_text()), 'HEAD') if local_tree_json else {}
        skipped = set()
        if local_tree_json:
            # S = skip-worktree. Never mask a missing ordinary file or a
            # skipped text/manifest. Index SHA must still match HEAD.
            skipped = {row[2:] for row in run_git('ls-files', '-v', '-z', root=root).decode().split('\0') if row[:2] == 'S '}
            index = {}
            for row in run_git('ls-files', '--stage', '-z', root=root).decode().split('\0'):
                if row:
                    meta, name = row.split('\t', 1)
                    _, sha, stage = meta.split()
                    if stage == '0':
                        index[name] = sha
        names = run_git('ls-files', '-z', '--cached', '--others', '--exclude-standard', root=root).decode().split('\0')
        for name in set(names) - {''}:
            fs = root / name
            if not fs.is_file():
                if name in skipped:
                    if is_readable(name):
                        raise RuntimeError(f'Sparse checkout lacks required text: {name}')
                    if name not in api or index.get(name) != api[name][0]:
                        raise RuntimeError(f'Sparse checkout metadata/INDEX mismatch: {name}')
                    sizes[name] = api[name][1]
                continue
            sizes[name] = fs.stat().st_size
            if is_readable(name):
                texts[name] = fs.read_text(encoding='utf-8-sig', errors='strict')
        return sizes, texts
    # CI's sparse checkout deliberately leaves image blobs absent.
    api = github_tree_sizes(root, ref) if api_sizes else None
    opts = ('-r', '-z') if api is not None else ('-r', '-l', '-z')
    raw = run_git('ls-tree', *opts, ref, root=root)
    wanted = []
    for row in raw.decode().split('\0'):
        if not row:
            continue
        meta, name = row.split('\t', 1)
        _, kind, sha, *size = meta.split()
        if kind != 'blob':
            continue
        if api is not None:
            if name not in api or api[name][0] != sha:
                raise RuntimeError(f'Mismatched GitHub metadata: {name}')
            sizes[name] = api[name][1]
        else:
            sizes[name] = int(size[0])
        if is_readable(name):
            wanted.append((name, sha))
    if api is not None and set(api) != set(sizes):
        raise RuntimeError('GitHub/Git tree paths differ; size check stopped')
    # Batch I/O: one child process, not one Git command/file.
    data = subprocess.run(['git', 'cat-file', '--batch'], input=''.join(sha+'\n' for _, sha in wanted).encode(), cwd=root, check=True, stdout=subprocess.PIPE).stdout
    offset = 0
    for name, sha in wanted:
        end = data.index(b'\n', offset)
        obj, kind, n = data[offset:end].split()
        if obj.decode() != sha or kind != b'blob':
            raise RuntimeError(f'Git blob mismatch: {name}')
        start = end + 1
        stop = start + int(n)
        texts[name] = data[start:stop].decode('utf-8-sig')
        offset = stop + 1
    return sizes, texts


class UniqueSafeLoader(yaml.SafeLoader):
    """Safe YAML plus rejection of duplicate mapping keys."""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as err:
                raise yaml.constructor.ConstructorError(
                    'while constructing a mapping', node.start_mark,
                    'unhashable mapping key', key_node.start_mark,
                ) from err
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    'while constructing a mapping', node.start_mark,
                    f'duplicate key: {key!r}', key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def content_page(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return (len(parts) > 1 and parts[0] in CONTENT_TOPICS and
            parts[-1] != 'README.md' and
            not path.startswith('05_GUIDE_SCRIPTS/LIVE_STORIES/'))


def split_frontmatter(text: str):
    start = FRONT_START.match(text)
    if not start:
        return None, None
    close = FRONT_END.search(text, start.end())
    if not close:
        return None, start.end()
    end = close.end()
    if start.group('hidden'):
        comment_end = re.match(r'\r?\n-->[ \t]*(?:\r?\n|$)', text[end:])
        if not comment_end:
            return None, end
        end += comment_end.end()
    return text[start.end():close.start()], end


def metadata_errors(path: str, text: str):
    raw, end = split_frontmatter(text)
    if raw is None:
        kind = 'missing_frontmatter' if end is None else 'invalid_yaml'
        yield kind, path, 'opening --- expected' if end is None else 'closing --- expected'
        return
    try:
        # SafeLoader prevents executable Python constructors. Duplicate keys
        # are ambiguous for downstream indexes, so reject them too.
        data = yaml.load(raw, Loader=UniqueSafeLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as err:
        mark = getattr(err, 'problem_mark', None)
        reason = getattr(err, 'problem', None) or type(err).__name__
        yield 'invalid_yaml', path, (f'line {mark.line + 2}: ' if mark else '') + reason
        return
    if not isinstance(data, dict):
        yield 'invalid_yaml', path, 'frontmatter must be a mapping'
        return
    missing = METADATA_KEYS - data.keys()
    for key in sorted(missing):
        yield 'missing_metadata_key', path, key
    region = data.get('region')
    if 'region' in data and (not isinstance(region, str) or region not in REGION_BOUNDS):
        yield 'invalid_metadata', path, 'region: expected Сочи, Сириус or Абхазия'
    for key in ('district', 'era', 'category', 'routes'):
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            yield 'invalid_metadata', path, f'{key}: expected a list of non-empty strings'
        elif len(value) != len(set(value)):
            yield 'invalid_metadata', path, f'{key}: duplicate list entries'
    if 'updated' in data and data['updated'] is not None:
        value = data['updated']
        try:
            if isinstance(value, date) and not isinstance(value, datetime):
                pass
            elif isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                date.fromisoformat(value)
            else:
                raise ValueError('not an ISO date')
        except ValueError:
            yield 'invalid_metadata', path, 'updated: expected an ISO date or null'
    if 'status' in data and (not isinstance(data['status'], str) or not data['status'].strip()):
        yield 'invalid_metadata', path, 'status: expected a non-empty string'
    if not text.startswith('<!--'):
        yield 'visible_metadata', path, 'wrap YAML in an HTML comment so GitHub does not display a table'
    if 'coords' in data and data['coords'] is not None:
        coords = data['coords']
        if not isinstance(coords, dict):
            yield 'invalid_coords', path, 'expected null or a mapping with lat, lon, point'
            return
        lat, lon, point = (coords.get(key) for key in ('lat', 'lon', 'point'))
        if not isinstance(point, str) or not point.strip():
            yield 'invalid_coords', path, 'point: expected a non-empty string'
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)) for v in (lat, lon)):
            yield 'invalid_coords', path, 'lat/lon: expected finite numbers'
            return
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            yield 'invalid_coords', path, 'lat/lon outside global bounds'
            return
        if isinstance(region, str) and region in REGION_BOUNDS:
            south, north, west, east = REGION_BOUNDS[region]
            if not (south <= lat <= north and west <= lon <= east):
                yield 'invalid_coords', path, f'lat/lon outside {region} envelope'


def raw_alt_warnings(body: str):
    alts = [m.group(1).replace(r'\]', ']') for m in MD_IMAGE_ALT.finditer(body)]
    for tag in HTML_IMG.findall(body):
        match = HTML_ALT.search(tag)
        if match:
            alts.append(next(v for v in match.groups() if v is not None))
    for value in alts:
        label = html.unescape(value).strip()
        if RAW_ALT.search(label):
            yield label


def markdown_body(text: str) -> str:
    """Ignore initial frontmatter and fenced code (examples are not links)."""
    raw, end = split_frontmatter(text)
    if raw is not None:
        text = text[end:]
    result, fence = [], ''
    for line in text.splitlines():
        m = re.match(r'^\s{0,3}(`{3,}|~{3,})', line)
        if m:
            mark = m.group(1)
            if not fence:
                fence = mark
                continue
            if mark[0] == fence[0] and len(mark) >= len(fence):
                fence = ''
                continue
        if not fence:
            result.append(line)
    return '\n'.join(result)


def parse_targets(text: str):
    """Markdown inline/reference destinations and HTML href/src attributes."""
    for m in LINK_START.finditer(text):
        i = m.end()
        if i >= len(text):
            continue
        if text[i] == '<':
            end = text.find('>', i+1)
            if end != -1:
                yield text[i+1:end]
            continue
        # Balanced parentheses in e.g. URL filenames, optional titles after a space.
        start, depth = i, 0
        while i < len(text):
            char = text[i]
            if char == '\\' and i+1 < len(text):
                i += 2
                continue
            if char == '(':
                depth += 1
            elif char == ')':
                if depth == 0:
                    break
                depth -= 1
            elif char.isspace() and depth == 0:
                break
            i += 1
        if i > start and i < len(text):
            yield re.sub(r'\\([() ])', r'\1', text[start:i])
    for m in REF_DEF.finditer(text):
        yield m.group(1) or m.group(2)
    yield from HTML_LINK.findall(text)


def github_slug(title: str) -> str:
    # GitHub headings use rendered text, lowercased, minus punctuation.
    title = re.sub(r'!?\[([^\]]+)\]\([^)]*\)', r'\1', title)
    title = html.unescape(re.sub(r'<[^>]+>', '', title)).strip().lower()
    title = re.sub(r'[`*~]', '', title)
    title = re.sub(r'[^\w\- ]', '', title, flags=re.UNICODE)
    return title.replace(' ', '-')


def anchors(text: str) -> set[str]:
    out = set(HTML_ANCHOR.findall(text))
    seen = set()
    for m in re.finditer(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$', text, re.M):
        base = github_slug(m.group(1))
        if not base:
            continue
        slug, n = base, 1
        while slug in seen:
            slug = f'{base}-{n}'
            n += 1
        seen.add(slug)
        out.add(slug)
    for m in re.finditer(r'^([^\n]+)\n\s*(?:={2,}|-{2,})\s*$', text, re.M):
        base = github_slug(m.group(1))
        if base:
            out.add(base)
    return out


def resolve_target(source: str, target: str) -> tuple[str, str] | None:
    target = html.unescape(target.strip())
    if not target:
        return None
    try:
        u = urlsplit(target)
    except ValueError:
        return None
    if u.scheme or u.netloc:
        # Fixed links to this repository's current branch are also internal.
        # Immutable historical SHAs and unrelated websites are not checked.
        if u.netloc.lower() == 'github.com':
            prefix = '/kozlovartur-cyber/artur-guide-knowledge/'
            for kind in ('blob/main/', 'tree/main/'):
                if u.path.startswith(prefix + kind):
                    return unquote(u.path[len(prefix + kind):]), unquote(u.fragment)
        return None
    path = unquote(u.path)
    if not path:
        return source, unquote(u.fragment)
    if path.startswith('/'):
        path = path.lstrip('/')
    else:
        path = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    return path, unquote(u.fragment)


def manifest_paths(path: str, text: str, paths: set[str]) -> set[str]:
    """Only actual file path/name fields, and keyed supplement manifests."""
    data = json.loads(text)
    result = set()
    fields = {'file', 'filename', 'image_file', 'path', 'local_path', 'relative_path', 'retained_file', 'previous_image_file'}

    def add(value):
        if not isinstance(value, str) or not is_image(value) or re.match(r'\w+://', value):
            return
        value = unquote(value).replace('\\', '/')
        options = [value, posixpath.normpath(posixpath.join(posixpath.dirname(path), value)), '07_MEDIA/'+value]
        for candidate in options:
            if candidate in paths:
                result.add(candidate)
                break

    def visit(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in fields:
                    add(v)
                if is_image(k) and isinstance(v, dict):
                    add(k)
                visit(v)
        elif isinstance(obj, list):
            for v in obj:
                visit(v)
    visit(data)
    return result


def source_candidates(path: str, body: str, linked: set[str]) -> bool:
    """Structural citation check, not an assessment of truth or authority."""
    # A bibliography/inline source paragraph may use printed literature only.
    for m in SOURCE_HEADING.finditer(body):
        tail = body[m.end():]
        entry = re.split(r'^\s{0,3}#{1,6}\s+', tail, maxsplit=1, flags=re.M)[0]
        if len(re.sub(r'[\s:*_#-]', '', entry)) >= 15:
            return True
    # Inline non-image web references are legitimate sources structurally.
    for x in EXTERNAL.findall(body):
        try:
            if not is_image(urlsplit(x).path):
                return True
        except ValueError:
            pass
    if any(x.startswith('06_SOURCES/') for x in linked):
        return True
    # Route cards can reference documented object dossiés instead of copying
    # all bibliographies.
    return path.startswith('04_ROUTES/') and any(x.split('/')[0] in SOURCE_TOPICS - {'04_ROUTES'} for x in linked if '/' in x)


def audit(sizes: dict[str, int], texts: dict[str, str]):
    paths = set(sizes)
    dirs = {''}
    for p in paths:
        dirs.update(str(parent) for parent in PurePosixPath(p).parents)
    bodies = {p: markdown_body(t) for p, t in texts.items() if p.lower().endswith('.md')}
    doc_anchors = {p: anchors(b) for p, b in bodies.items()}
    issues, archive_issues = set(), set()
    alt_warnings = []
    metadata_count = 0
    nav_links, direct_index_links, all_links = set(), set(), defaultdict(set)
    image_refs, manifest_refs = set(), set()
    for p, body in bodies.items():
        report = archive_issues if p.startswith('docs/archive/') else issues
        if content_page(p):
            metadata_count += 1
            issues.update(metadata_errors(p, texts[p]))
        if not p.startswith('docs/archive/'):
            alt_warnings.extend((p, label) for label in raw_alt_warnings(body))
        for target in parse_targets(body):
            found = resolve_target(p, target)
            if found is None:
                continue
            dest, fragment = found
            if dest not in paths and dest not in dirs:
                report.add(('broken_path', p, dest or target))
                continue
            all_links[p].add(dest)
            if is_image(dest) and dest in paths and not p.startswith('docs/archive/'):
                image_refs.add(dest)
            if fragment and dest in doc_anchors and fragment not in doc_anchors[dest]:
                report.add(('broken_anchor', p, dest+'#'+fragment))
            if PurePosixPath(p).name == 'README.md' or p == '06_SOURCES/SOURCES.md':
                direct_index_links.add(dest)

    # Follow navigational index pages recursively (not arbitrary article links).
    # Gallery and source index pages are real entry points despite filenames.
    def nav_page(p):
        return (PurePosixPath(p).name == 'README.md' or
                p.startswith('06_SOURCES/SOURCES') and p.endswith('.md') or
                p in {'07_MEDIA/GAGRA_PRE1917.md', '07_MEDIA/GAGRA_LATER.md', '07_MEDIA/SOCHI_PHOTOS.md'})
    pending = ['README.md']
    visited = set()
    while pending:
        p = pending.pop()
        if p in visited:
            continue
        visited.add(p)
        for dest in all_links[p]:
            nav_links.add(dest)
            if nav_page(dest):
                pending.append(dest)
            elif dest in dirs and dest+'/README.md' in bodies:
                nav_links.add(dest+'/README.md')
                pending.append(dest+'/README.md')
    for p, text in texts.items():
        if p.startswith('07_MEDIA/') and p.lower().endswith('.json'):
            try:
                manifest_refs.update(manifest_paths(p, text, paths))
            except (ValueError, TypeError) as err:
                issues.add(('invalid_manifest', p, str(err)))
    images = {p for p in paths if is_image(p)}
    # Manifested archived originals are valid even if excluded from galleries.
    for p in images - image_refs - manifest_refs:
        issues.add(('orphan_image', p, ''))
    for p, body in bodies.items():
        parts = p.split('/')
        if parts[0] not in TOPICS or parts[-1] == 'README.md':
            continue
        if p not in nav_links and not p.startswith('05_GUIDE_SCRIPTS/LIVE_STORIES/'):
            issues.add(('not_indexed', p, ''))
        if parts[0] in SOURCE_TOPICS and not source_candidates(p, body, all_links[p]):
            issues.add(('missing_sources', p, ''))
    for d in sorted(dirs):
        if d.startswith('02_SOCHI/') and len(PurePosixPath(d).parts) == 2 and any(p.startswith(d+'/') and p.endswith('.md') for p in paths):
            index = d+'/README.md'
            if index not in paths:
                issues.add(('missing_index', index, ''))
            else:
                if index not in all_links['02_SOCHI/README.md'] and d not in all_links['02_SOCHI/README.md']:
                    issues.add(('not_indexed', index, '02_SOCHI/README.md'))
                for member in sorted(p for p in bodies if posixpath.dirname(p) == d and p != index):
                    if member not in all_links[index]:
                        issues.add(('index_missing_entry', index, member))
    gross_large = {p:s for p,s in sizes.items() if s > MAX_BYTES}
    planned_large = {p:s for p,s in gross_large.items() if p in manifest_refs}
    for p in gross_large.keys() - planned_large.keys():
        issues.add(('large_unplanned', p, ''))
    direct_misses = sorted(p for p in bodies if p.split('/')[0] in TOPICS and PurePosixPath(p).name != 'README.md' and p not in direct_index_links and not p.startswith('05_GUIDE_SCRIPTS/LIVE_STORIES/'))
    return issues, archive_issues, {
        'markdown': len(bodies), 'images': len(images), 'image_links': len(image_refs),
        'manifested_images': len(manifest_refs), 'unmanifested_images': sorted(images - manifest_refs),
        'direct_index_misses': direct_misses, 'metadata': metadata_count,
        'alt_warnings': sorted(alt_warnings), 'planned_large': len(planned_large),
        'large': len(gross_large), 'large_bytes': sum(gross_large.values()), 'sizes': gross_large,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--baseline', metavar='GIT_REF', help='Report all and fail only issues added since this ref')
    ap.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument('--github-tree-api', action='store_true', help='CI sparse checkout: committed HEAD with authenticated exact tree sizes')
    ap.add_argument('--local-tree-json', type=Path, help='Local sparse checkout: official recursive GitHub tree JSON for HEAD, with all text and manifests present')
    ap.add_argument('--report-only', action='store_true', help='Diagnostic report, exit 0 even with issues')
    args = ap.parse_args()
    if args.github_tree_api and args.local_tree_json:
        ap.error('--github-tree-api and --local-tree-json are mutually exclusive')
    sizes, texts = git_snapshot(args.root, 'HEAD' if args.github_tree_api else None, api_sizes=args.github_tree_api, local_tree_json=args.local_tree_json)
    current, archived, stats = audit(sizes, texts)
    previous = set()
    if args.baseline:
        old_sizes, old_texts = git_snapshot(args.root, args.baseline, api_sizes=args.github_tree_api)
        previous, _, _ = audit(old_sizes, old_texts)
    fresh = current - previous
    # Existing unplanned files may not grow further above the threshold.
    if args.baseline:
        for kind, p, _ in current & previous:
            if kind == 'large_unplanned' and sizes[p] > old_sizes.get(p, 0):
                fresh.add(('large_unplanned_grew', p, f'{old_sizes[p]} -> {sizes[p]} bytes'))
    print(f"Markdown: {stats['markdown']}; local images: {stats['images']}; referenced in Markdown: {stats['image_links']}; registered in manifests: {stats['manifested_images']}")
    print(f"Unmanifested local images (informational): {len(stats['unmanifested_images'])}")
    for path in stats['unmanifested_images']:
        print(f'[info] unmanifested_image: {path}')
    print(f"Direct README/source-index omissions (may be reachable through galleries): {len(stats['direct_index_misses'])}")
    for path in stats['direct_index_misses']:
        print(f'[info] direct_index_omission: {path}')
    print(f"Content files checked for YAML frontmatter: {stats['metadata']}")
    print(f"Raw image alt text warnings (non-blocking): {len(stats['alt_warnings'])}")
    for path, label in stats['alt_warnings']:
        print(f'[warn] raw_alt: {path} -> {label}')
    print(f"Files > 2 MiB: {stats['large']} ({stats['planned_large']} with archive manifest; {stats['large_bytes']:,} bytes in total)")
    print('All current issues:', dict(sorted(Counter(x[0] for x in current).items())))
    if args.baseline:
        print('Resolved:', dict(sorted(Counter(x[0] for x in previous-current).items())))
        print('New/regressions:', dict(sorted(Counter(x[0] for x in fresh).items())))
    for kind, p, detail in sorted(current | fresh):
        tag = 'NEW' if (kind, p, detail) in fresh else 'legacy'
        print(f'[{tag}] {kind}: {p}' + (f' -> {detail}' if detail else ''))
    if archived:
        print(f'Historical archive link notices (non-blocking): {len(archived)}')
        for kind,p,detail in sorted(archived):
            print(f'[archive] {kind}: {p} -> {detail}')
    print('Structural checks only: no external availability, historical truth, or photo licensing claims.')
    return int(bool(fresh) and not args.report_only)


if __name__ == '__main__':
    sys.exit(main())
