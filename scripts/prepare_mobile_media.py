#!/usr/bin/env python3
"""Build a local mobile copy of referenced/manifested images, never edit originals.

Run from a complete Git checkout: python3 scripts/prepare_mobile_media.py
The manifest maps original repo-relative paths to files relative to build/mobile_media.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageOps

from check_kb import is_image, manifest_paths, markdown_body, parse_targets, resolve_target

MAX_SIDE = 1600
HEAVY_BYTES = 3 * 1024**2 // 2
QUALITY = 82
SCHEMA = 'artur-guide-mobile-media-v1'


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=root).decode('utf-8')


def checked_path(root: Path, relative: str) -> Path:
    """Reject paths outside this checkout and all symlink components."""
    path = PurePosixPath(relative)
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise ValueError(f'Unsafe path: {relative}')
    result = root
    for part in path.parts:
        result /= part
        if result.is_symlink():
            raise ValueError(f'Symlink not supported: {result}')
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError(f'Outside checkout: {relative}')
    return result


def discover(root: Path) -> tuple[set[str], set[str], set[str]]:
    """Use the same reference rules as check_kb.py, excluding historical logs."""
    paths = set(git(root, 'ls-files', '-z').split('\0')) - {''}
    markdown_images, archive_images, scenario_images = set(), set(), set()
    for path in sorted(paths):
        if path.startswith('docs/archive/'):
            continue
        if path.lower().endswith('.md'):
            body = markdown_body(checked_path(root, path).read_text(encoding='utf-8-sig'))
            for target in parse_targets(body):
                found = resolve_target(path, target)
                if found is not None:
                    dest, _ = found
                    if dest in paths and is_image(dest):
                        markdown_images.add(dest)
                        if path.startswith('05_GUIDE_SCRIPTS/'):
                            scenario_images.add(dest)
        elif path.startswith('07_MEDIA/') and path.lower().endswith('.json'):
            content = checked_path(root, path).read_text(encoding='utf-8-sig')
            archive_images.update(manifest_paths(path, content, paths))
    return markdown_images, archive_images, scenario_images


def file_hash(path: Path) -> str:
    digest = sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_one(root: Path, stage: Path, source: str) -> tuple[str, dict]:
    src = checked_path(root, source)
    source_bytes = src.stat().st_size
    source_hash = file_hash(src)
    # Keep the original filename as a directory; same stems and different
    # source extensions can never collide when transcoding to WebP.
    dest_dir = checked_path(stage, f'files/{source}')
    dest_dir.mkdir(parents=True, exist_ok=True)
    source_size = image_size = None
    source_frames = None
    if src.suffix.lower() == '.svg':
        dest = dest_dir / 'mobile.svg'
        shutil.copyfile(src, dest)
        method = 'copy-vector'
    else:
        with Image.open(src) as original:
            source_size = list(original.size)
            source_frames = getattr(original, 'n_frames', 1)
            orientation = original.getexif().get(274, 1)
            convert = (source_bytes > HEAVY_BYTES or max(original.size) > MAX_SIDE
                       or orientation not in (None, 1))
            if not convert:
                # Small, already mobile-sized images need no quality loss.
                # Some archived JPEG-named files actually contain WebP.
                extension = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}.get(original.format, src.suffix.lower())
                dest = dest_dir / ('mobile' + extension)
                shutil.copyfile(src, dest)
                method = 'copy-raster'
                image_size = source_size
            else:
                method = 'webp'
                if source_frames != 1:
                    # GoPro MPO/JPEG can contain a primary photo plus embedded
                    # dependent thumbnails. Rescale the actual primary photo
                    # only when metadata explicitly proves all other frames
                    # are thumbnails, not stereo images or animation.
                    entries = getattr(original, 'mpinfo', {}).get(45058, [])
                    primary = entries[0].get('Attribute', {}) if entries else {}
                    auxiliaries = [e.get('Attribute', {}) for e in entries[1:]]
                    if (original.format == 'MPO' and len(entries) == source_frames
                            and primary.get('RepresentativeImageFlag')
                            and primary.get('MPType') == 'Baseline MP Primary Image'
                            and all(a.get('DependentChildImageFlag')
                                    and str(a.get('MPType', '')).startswith('Large Thumbnail')
                                    for a in auxiliaries)):
                        original.seek(0)
                        method = 'webp-primary-mpo'
                    else:
                        raise ValueError('Multi-frame image needs a separate policy; refusing to discard distinct frames')
                image = ImageOps.exif_transpose(original)
                profile = image.info.get('icc_profile') if image.mode in {'RGB', 'RGBA', 'P'} else None
                transparency = ('A' in image.getbands() or 'transparency' in image.info)
                image = image.convert('RGBA' if transparency else 'RGB')
                image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
                image_size = list(image.size)
                dest = dest_dir / 'mobile.webp'
                options = {'quality': QUALITY, 'method': 4}
                if profile:
                    options['icc_profile'] = profile
                image.save(dest, format='WEBP', **options)
        with Image.open(dest) as result:
            if list(result.size) != image_size or max(result.size) > MAX_SIDE:
                raise ValueError(f'Invalid mobile dimensions: {result.size}')
            result.verify()
    if src.stat().st_size != source_bytes or file_hash(src) != source_hash:
        raise RuntimeError('Source changed during preparation')
    return source, {
        'output': dest.relative_to(stage).as_posix(),
        'source_bytes': source_bytes,
        'source_sha256': source_hash,
        'source_dimensions': source_size,
        'source_frames': source_frames,
        'output_bytes': dest.stat().st_size,
        'output_sha256': file_hash(dest),
        'output_dimensions': image_size,
        'method': method,
    }


def check_previous(output: Path) -> None:
    """Only replace directories wholly owned by a previous successful run."""
    if not output.exists():
        return
    if not output.is_dir() or output.is_symlink():
        raise ValueError(f'Not a generated directory: {output}')
    marker = output / 'manifest.json'
    if not marker.is_file() or marker.is_symlink():
        raise ValueError(f'Existing directory is not a mobile-media build: {output}')
    previous = json.loads(marker.read_text(encoding='utf-8'))
    if previous.get('schema') != SCHEMA or not isinstance(previous.get('files'), dict):
        raise ValueError(f'Unrecognised mobile-media manifest: {marker}')
    expected = {'manifest.json'}
    for record in previous['files'].values():
        relative = record['output']
        path = checked_path(output, relative)
        if not path.is_file() or file_hash(path) != record['output_sha256']:
            raise ValueError(f'Previous output was modified or removed: {relative}')
        expected.add(relative)
    actual = set()
    for path in output.rglob('*'):
        if path.is_symlink():
            raise ValueError(f'Unexpected symlink in output: {path}')
        if path.is_file():
            actual.add(path.relative_to(output).as_posix())
    if actual != expected:
        raise ValueError('Previous output has missing or unrelated files; move it aside before rebuilding')


def subset_stats(files: dict, subset: set[str]) -> dict:
    before = sum(files[p]['source_bytes'] for p in subset)
    after = sum(files[p]['output_bytes'] for p in subset)
    return {'count': len(subset), 'source_bytes': before, 'output_bytes': after,
            'saved_bytes': before - after,
            'saved_percent': round((before - after) / before * 100, 2) if before else 0}


def prepare(root: Path, workers: int = 4) -> dict:
    root = root.resolve()
    if Path(git(root, 'rev-parse', '--show-toplevel').strip()).resolve() != root:
        raise ValueError('Use the root of a complete Git checkout')
    build = checked_path(root, 'build')
    output = checked_path(root, 'build/mobile_media')
    if not git(root, 'check-ignore', '--', 'build/mobile_media/manifest.json').strip():
        raise ValueError('build/mobile_media must be ignored by Git')
    check_previous(output)
    markdown, archive, scenarios = discover(root)
    sources = markdown | archive
    if not sources:
        raise ValueError('No local images found')
    missing = [p for p in sorted(sources) if not checked_path(root, p).is_file()]
    if missing:
        raise ValueError(f'Complete checkout required; missing {len(missing)} images: {", ".join(missing[:5])}')
    build.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.mobile_media-stage-', dir=build))
    files = {}
    try:
        # Publish only after every image and its hash has been validated.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {p: pool.submit(prepare_one, root, stage, p) for p in sorted(sources)}
            for i, (path, future) in enumerate(futures.items(), 1):
                try:
                    key, record = future.result()
                except Exception as exc:
                    raise RuntimeError(f'{path}: {exc}') from exc
                files[key] = record
                if i % 200 == 0:
                    print(f'Prepared {i}/{len(sources)}', flush=True)
        for path, record in files.items():
            record['referenced_in_markdown'] = path in markdown
            record['in_archive_manifest'] = path in archive
            record['referenced_in_scenarios'] = path in scenarios
        # Both decimal MB and binary MiB are reported, avoiding ambiguous units.
        groups = {
            'all': sources,
            'markdown_referenced': markdown,
            'archive_only': archive - markdown,
            'scenarios': scenarios,
            'scenarios_over_1_5_MB': {p for p in scenarios if files[p]['source_bytes'] > 1_500_000},
            'scenarios_over_1_5_MiB': {p for p in scenarios if files[p]['source_bytes'] > HEAVY_BYTES},
            'all_over_2_MB': {p for p in sources if files[p]['source_bytes'] > 2_000_000},
            'all_over_2_MiB': {p for p in sources if files[p]['source_bytes'] > 2 * 1024**2},
        }
        manifest = {
            'schema': SCHEMA,
            'source_commit': git(root, 'rev-parse', 'HEAD').strip(),
            'max_raster_side_px': MAX_SIDE,
            'heavy_threshold_bytes': HEAVY_BYTES,
            'webp_quality': QUALITY,
            'statistics': {name: subset_stats(files, paths) for name, paths in groups.items()},
            'files': files,
        }
        (stage / 'manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
        )
        check_previous(output)
        backup = None
        if output.exists():
            backup = Path(tempfile.mkdtemp(prefix='.mobile_media-previous-', dir=build))
            backup.rmdir()
            output.rename(backup)
        try:
            stage.rename(output)
        except BaseException:
            if backup is not None:
                backup.rename(output)
            raise
        if backup is not None:
            shutil.rmtree(backup)
        return manifest
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--workers', type=int, default=min(4, os.cpu_count() or 1))
    args = parser.parse_args()
    if not 1 <= args.workers <= 8:
        parser.error('--workers must be between 1 and 8')
    try:
        manifest = prepare(args.root, args.workers)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as err:
        print(f'Mobile media preparation failed: {err}', file=sys.stderr)
        return 1
    print(json.dumps(manifest['statistics'], ensure_ascii=False, indent=2))
    print('Output: build/mobile_media/manifest.json (originals unchanged)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
