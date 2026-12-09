#!/usr/bin/env python3
"""Package an immutable backend source and compiled artifact for native release."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
spec = importlib.util.spec_from_file_location('runtime_patch', Path(__file__).with_name('prepare-runtime-patch.py'))
runtime_patch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime_patch)


def tree_hash(root):
    rows = []
    for path in sorted(Path(root).rglob('*')):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise AssertionError('Native source artifacts cannot contain symlinks')
        if path.is_file():
            rows.append((relative, hashlib.sha256(path.read_bytes()).hexdigest()))
        elif not path.is_dir():
            raise AssertionError('Native source artifacts can contain only files and directories')
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revision', required=True)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--output', type=Path, default=Path('.ci-native-source'))
    args = parser.parse_args()
    assert re.fullmatch(r'[0-9a-f]{40}', args.revision)
    root = args.root.resolve()
    backend = root / 'backend'
    source = backend / 'src'
    compiled = backend / 'dist/src'
    output = args.output.resolve()
    assert source.is_dir() and compiled.is_dir(), 'Build backend/dist before packaging native source'
    assert not output.exists() and not output.is_symlink(), 'Refusing to reuse native source output'
    output.mkdir(mode=0o700, parents=True)
    shutil.copytree(source, output / 'src', symlinks=False)
    shutil.copytree(compiled, output / 'dist-src', symlinks=False)
    contract = runtime_patch.source_contract(root)
    manifest = {
        'schema_version': 1,
        'source_commit': args.revision,
        'repository': 'subculture-collective/backline',
        'backend_source_sha256': contract,
        'source_tree_sha256': tree_hash(output / 'src'),
        'dist_tree_sha256': tree_hash(output / 'dist-src'),
    }
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')
    for path in output.rglob('*'):
        if path.is_file():
            path.chmod(0o600)
    print(json.dumps({'result': 'PASS', 'revision': args.revision,
                      'source_files': sum(1 for p in (output / 'src').rglob('*') if p.is_file()),
                      'compiled_files': sum(1 for p in (output / 'dist-src').rglob('*') if p.is_file()),
                      'source_tree_sha256': manifest['source_tree_sha256'],
                      'dist_tree_sha256': manifest['dist_tree_sha256']}))


if __name__ == '__main__':
    main()
