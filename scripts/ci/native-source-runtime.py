#!/usr/bin/env python3
"""Promote a source-built Backline release into the pinned native services."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback

spec = importlib.util.spec_from_file_location('native', Path(__file__).with_name('native-runtime.py'))
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)

CHECKS = [
    'Backend CI / Lint, types, schema and build (push)',
    'Backend CI / PostgreSQL migrations and integration suite (push)',
    'Backend CI / Native runtime dependency candidate (push)',
    'Tests / Backend Tests (push)', 'Tests / E2E Tests (push)',
    'Frontend CI / Frontend quality (push)',
    'Security qualification / Backend dependency audit (push)',
    'Security qualification / Frontend dependency audit (push)',
    'Security qualification / Verified secrets scan (push)',
    'Docker qualification / Build and inspect backend image (push)',
    'Docker qualification / Build and serve dashboard image (push)',
    'Docker qualification / Validate Compose definitions (push)',
]
UNITS = native.UNITS
TIMER = native.TIMER
RECOVERY_UNIT = 'backline-native-source-recovery.service'


def tree_hash(root):
    root = Path(root)
    rows = []
    for path in sorted(root.rglob('*')):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise AssertionError('Native source trees cannot contain symlinks')
        if path.is_file():
            rows.append((name, hashlib.sha256(path.read_bytes()).hexdigest()))
        elif not path.is_dir():
            raise AssertionError('Native source trees can contain only files and directories')
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


def tea_api(endpoint):
    result = subprocess.run(['tea', 'api', '--login', 'subcult-agent', endpoint], cwd=Path.home(),
                            capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Gitea qualification request failed')
    return result.stdout


def write_atomic(path, body):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.backline-source-', delete=False) as output:
        temporary = Path(output.name)
        output.write(body)
        output.flush()
        os.fsync(output.fileno())
    try:
        os.chmod(temporary, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def qualify(profile, revision, receiver):
    deadline = time.monotonic() + 600
    assert json.loads(tea_api('/user'))['login'] == 'subcult-agent'
    while True:
        receiver.assert_current_main(profile, revision)
        result = json.loads(tea_api('/repos/subculture-collective/backline/commits/' + revision + '/status'))
        statuses = {entry['context']: entry['status'] for entry in result['statuses']}
        required_failures = [name for name in CHECKS if statuses.get(name) in ['failure', 'error']]
        assert not required_failures, 'Required source qualification failed: ' + ', '.join(required_failures)
        if all(statuses.get(name) == 'success' for name in CHECKS):
            return
        assert time.monotonic() < deadline, 'Source qualification remains incomplete'
        time.sleep(10)


def source_files(root):
    root = Path(root)
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink():
            raise AssertionError('Native source trees cannot contain symlinks')
        if path.is_file() and '__tests__' not in path.parts and '.test.' not in path.name:
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def verify_source_contract(profile, payload, manifest, revision):
    repository = Path(profile['source_cache'])
    native.run(['git', '--git-dir', str(repository), 'fetch', '--no-tags', '--depth=2',
                'https://git.subcult.tv/subculture-collective/backline.git', 'refs/heads/main'])
    assert native.run(['git', '--git-dir', str(repository), 'rev-parse', 'FETCH_HEAD']).decode().strip() == revision
    assert manifest['schema_version'] == 1 and manifest['source_commit'] == revision
    assert manifest['repository'] == profile['repository']
    source = Path(payload) / 'src'
    compiled = Path(payload) / 'dist-src'
    assert tree_hash(source) == manifest['source_tree_sha256']
    assert tree_hash(compiled) == manifest['dist_tree_sha256']
    assert source_files(source) == {key.removeprefix('src/'): value
                                    for key, value in manifest['backend_source_sha256'].items()
                                    if key.startswith('src/')}

    # Independently compare the transferred source tree and non-source contract
    # with the commit in the host's private source cache.
    parent_revision = native.run(['git', '--git-dir', str(repository), 'rev-parse', revision + '^1']).decode().strip()
    with tempfile.TemporaryDirectory(prefix='backline-source-contract-') as temporary:
        roots = {'target': Path(temporary) / 'target', 'parent': Path(temporary) / 'parent'}
        for label, commit in [('target', revision), ('parent', parent_revision)]:
            roots[label].mkdir()
            archive = subprocess.Popen(['git', '--git-dir', str(repository), 'archive', commit, 'backend'],
                                       stdout=subprocess.PIPE)
            with tarfile.open(fileobj=archive.stdout, mode='r|') as source_tar:
                source_tar.extractall(roots[label], filter='data')
            assert archive.wait() == 0
        spec_patch = importlib.util.spec_from_file_location('runtime_patch', Path(__file__).with_name('prepare-runtime-patch.py'))
        runtime_patch = importlib.util.module_from_spec(spec_patch)
        spec_patch.loader.exec_module(runtime_patch)
        expected_contract = runtime_patch.source_contract(roots['target'])
        parent_contract = runtime_patch.source_contract(roots['parent'])
        expected_source_tree = tree_hash(roots['target'] / 'backend/src')
    assert expected_contract == manifest['backend_source_sha256']
    assert expected_source_tree == manifest['source_tree_sha256']
    for role, service in profile['native_services'].items():
        before = service['source_sha256']
        assert set(before) == set(parent_contract), 'Registered source does not match the selected revision parent'
        differences = service.get('allowed_source_differences', [])
        for filename, expected in parent_contract.items():
            assert before[filename] == expected or filename in differences, \
                'Selected source revision is not a direct update from the installed native baseline'
        for filename, expected in manifest['backend_source_sha256'].items():
            if not filename.startswith('src/'):
                assert before[filename] == expected, 'Source release changes package, schema or migrations'
        backend = Path(service['backend'])
        current = source_files(backend / 'src')
        pinned = {key.removeprefix('src/'): value for key, value in before.items() if key.startswith('src/')}
        assert set(current) == set(pinned)
        assert all(current[name] == value or 'src/' + name in differences for name, value in pinned.items()), \
            'Installed source differs from its registered native baseline'
        for path in compiled.rglob('*.js'):
            subprocess.run(['/usr/bin/node', '--check', str(path)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return expected_contract


def stage_tree(backend, live, payload_tree, revision, role):
    backend = Path(backend)
    live = backend / live
    assert live.is_dir() and not live.is_symlink()
    staged = live.parent / ('.ci-source-' + role + '-' + revision)
    assert not staged.exists() and not staged.is_symlink(), 'Inspect retained source transaction before retrying'
    assert shutil.disk_usage(live.parent).free > 4 * 1024**3
    old_digest = tree_hash(live)
    shutil.copytree(payload_tree, staged, symlinks=False)
    assert tree_hash(staged) == tree_hash(payload_tree)
    return {'live': str(live), 'swap': str(staged), 'source_tree_sha256': old_digest,
            'candidate_tree_sha256': tree_hash(staged)}


def start_services(profile):
    native.run(['systemctl', '--user', 'reset-failed', *UNITS])
    native.run(['systemctl', '--user', 'start', UNITS[0]])
    deadline = time.monotonic() + 60
    while True:
        try:
            with native.urllib.request.urlopen(profile['api_ready_url'], timeout=5) as response:
                assert response.status == 200
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)
    native.run(['systemctl', '--user', 'start', UNITS[1]])


def recovery_files(profile, worker_path):
    worker_path = Path(worker_path).resolve()
    unit_path = Path.home() / '.config/systemd/user' / RECOVERY_UNIT
    dropin_dir = Path.home() / '.config/systemd/user'
    unit = ('[Unit]\nDescription=Recover interrupted Backline native source transactions\n'
            'Before=backline-api.service backline-bot.service\n\n[Service]\nType=oneshot\n'
            'ExecStart=/usr/bin/python3 ' + str(worker_path) + ' recover-all --profile ' +
            str(Path(profile['profile_path'])) + '\nRemainAfterExit=yes\n\n[Install]\nWantedBy=default.target\n')
    dropin = '[Unit]\nRequires=' + RECOVERY_UNIT + '\nAfter=' + RECOVERY_UNIT + '\n'
    return {
        unit_path: unit.encode(),
        dropin_dir / 'backline-api.service.d/60-native-source-recovery.conf': dropin.encode(),
        dropin_dir / 'backline-bot.service.d/60-native-source-recovery.conf': dropin.encode(),
    }


def install_path(profile_path, profile):
    worker = Path(__file__).resolve()
    worker_directory = worker.parent
    assert str(worker).startswith('/usr/local/lib/fleet-deploy/backline-native/source-'), \
        'Install the source worker in its root-owned fleet-deploy release directory first'
    assert worker.stat().st_uid == 0 and not (worker.stat().st_mode & 0o022)
    code_files = [worker, worker_directory / 'native-runtime.py', worker_directory / 'prepare-runtime-patch.py']
    assert all(path.is_file() and path.stat().st_uid == 0 and not (path.stat().st_mode & 0o022)
               for path in code_files)
    for path in code_files[1:]:
        assert native.digest(path) == profile['code_sha256'][path.name], \
            'The source worker bundle must use the registered native runtime helpers'
    bundle_hash = hashlib.sha256(''.join(hashlib.sha256(path.read_bytes()).hexdigest()
                                         for path in code_files).encode()).hexdigest()
    assert worker_directory.name == 'source-' + bundle_hash, 'Native source code bundle digest does not match its path'
    install_profile = dict(profile)
    install_profile['profile_path'] = str(profile_path)
    files = recovery_files(install_profile, worker)
    unit_path = Path.home() / '.config/systemd/user' / RECOVERY_UNIT
    newly_created = []
    replaced_files = {}
    original_profile = profile_path.read_bytes()
    native.service_pids()
    native.ready(profile, 0)
    node_path = Path('/usr/bin/node')
    assert node_path.is_file() and not node_path.is_symlink()
    node_version = native.run([str(node_path), '--version']).decode().strip()
    assert re.fullmatch(r'v22\.[0-9]+\.[0-9]+', node_version), 'Native source lane requires the qualified Node 22 runtime'
    previous_node_hash = profile['native_file_sha256'].get(str(node_path))
    assert previous_node_hash, 'The native profile must pin /usr/bin/node'
    accepted_node_hash = native.digest(node_path)
    pids = native.service_pids()
    process_hashes = {}
    for unit, pid in pids.items():
        executable = Path('/proc') / str(pid) / 'exe'
        assert executable.is_symlink() and os.readlink(executable) == str(node_path)
        process_hashes[unit] = native.digest(executable)
        assert process_hashes[unit] == accepted_node_hash, 'A native process is using a different Node executable'
    heartbeat = json.loads(Path('/tmp/backline-bot-ready.json').read_text())
    registration = {
        'schema_version': 1,
        'registered_at': datetime.now(timezone.utc).isoformat(),
        'source_worker_bundle_sha256': bundle_hash,
        'node_runtime': {'path': str(node_path), 'version': node_version,
                         'previous_sha256': previous_node_hash, 'accepted_sha256': accepted_node_hash,
                         'api_pid': pids['backline-api.service'], 'bot_pid': pids['backline-bot.service'],
                         'running_process_sha256': process_hashes,
                         'bot_heartbeat_updated_at': heartbeat['updatedAt']},
    }
    registration_path = Path(profile['state']) / 'source-path-registration' / (bundle_hash + '.json')
    registration_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if registration_path.exists():
        previous_registration = json.loads(registration_path.read_text())
        assert previous_registration['source_worker_bundle_sha256'] == bundle_hash
        assert previous_registration['node_runtime']['version'] == node_version
        assert previous_registration['node_runtime']['accepted_sha256'] == accepted_node_hash
    else:
        native.save(registration_path, registration)
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists():
            previous = path.read_bytes()
            expected = profile['native_file_sha256'].get(str(path))
            if expected:
                assert hashlib.sha256(previous).hexdigest() == expected, \
                    'Existing native source recovery file differs from its registered hash'
            else:
                assert previous == body, 'Unregistered native source recovery file differs from expected bytes'
            if previous != body:
                replaced_files[path] = previous
                write_atomic(path, body)
        else:
            write_atomic(path, body)
            newly_created.append(path)
    updated = json.loads(original_profile)
    updated['native_file_sha256'][str(node_path)] = accepted_node_hash
    for path in [*code_files, *files]:
        updated['native_file_sha256'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_atomic(profile_path, (json.dumps(updated, indent=2) + '\n').encode())
    native.run(['systemctl', '--user', 'daemon-reload'])
    if unit_path not in replaced_files:
        native.run(['systemctl', '--user', 'enable', '--now', RECOVERY_UNIT])
    native.run(['systemctl', '--user', 'is-active', RECOVERY_UNIT])
    native.validate_native(updated, updated['native_services']['api']['source_sha256'])
    return {'status': 'installed', 'recovery_unit': RECOVERY_UNIT,
            'pinned_files': [str(path) for path in [*code_files, *files]]}


def run_systemd_transaction(profile_path, revision, payload):
    worker = Path(__file__).resolve()
    base = ['/usr/bin/python3', str(worker)]
    args = ['--profile', str(profile_path), '--revision', revision]
    native.run([*base, 'preflight', *args, '--payload', str(payload)], timeout=900)
    recovery = shlex.join(base + ['recover', *args])
    command = ['systemd-run', '--user', '--wait', '--collect',
               '--unit=backline-native-source-' + revision[:16], '--property=Type=oneshot',
               '--property=TimeoutStartSec=900', '--property=TimeoutStopSec=300',
               '--property=ExecStopPost=' + recovery,
               *base, 'apply', *args, '--payload', str(payload)]
    native.run(command, timeout=960)
    state = Path(json.loads(profile_path.read_text())['state'])
    receipt = state / 'source-transactions' / revision / 'receipt.json'
    record = json.loads(receipt.read_text())
    assert record['status'] == 'deployed'
    return {'status': record['status'], 'revision': revision, 'receipt': str(receipt)}


def rollback(receipt, restart=True):
    journal = json.loads(Path(receipt).read_text())
    if not journal.get('activation_started'):
        if restart and journal['resume_timer_was_active']:
            native.run(['systemctl', '--user', 'start', TIMER])
        return
    profile = json.loads(Path(journal['profile_path']).read_text())
    if restart:
        native.run(['systemctl', '--user', 'stop', *UNITS])
    else:
        assert all(subprocess.run(['systemctl', '--user', 'is-active', '--quiet', unit],
                                  capture_output=True).returncode != 0 for unit in UNITS)
    for entry in reversed(journal['trees']):
        live, swap = Path(entry['live']), Path(entry['swap'])
        current = tree_hash(live)
        if current == entry['candidate_tree_sha256']:
            assert swap.exists() and tree_hash(swap) == entry['source_tree_sha256']
            native.exchange(live, swap)
        assert tree_hash(live) == entry['source_tree_sha256'], 'Recovery source differs from retained original'
    profile_path = Path(journal['profile_path'])
    current_profile = profile_path.read_bytes()
    if hashlib.sha256(current_profile).hexdigest() == journal['candidate_profile_sha256']:
        write_atomic(profile_path, Path(journal['previous_profile']).read_bytes())
    else:
        assert hashlib.sha256(current_profile).hexdigest() == journal['source_profile_sha256']
    if restart:
        profile = json.loads(profile_path.read_text())
        native.validate_native(profile, profile['native_services']['api']['source_sha256'])
        started_ms = time.time() * 1000
        start_services(profile)
        deadline = time.monotonic() + 60
        while True:
            try:
                native.ready(profile, started_ms)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        if journal['resume_timer_was_active']:
            native.run(['systemctl', '--user', 'start', TIMER])


def recover(receipt, restart=True):
    path = Path(receipt)
    if not path.exists():
        return
    journal = json.loads(path.read_text())
    if journal['status'] in ['deployed', 'rolled-back']:
        return
    journal['status'] = 'rolling-back'
    native.save(path, journal)
    rollback(path, restart)
    journal['status'] = 'rolled-back'
    native.save(path, journal)


def activate(profile_path, profile, payload, manifest, receiver):
    revision = manifest['source_commit']
    assert re.fullmatch(r'[0-9a-f]{40}', revision)
    receiver.assert_current_main(profile, revision)
    native.validate_native(profile, profile['native_services']['api']['source_sha256'])
    native.service_pids()
    native.ready(profile, 0)
    backup = native.check_backup(profile['backup_directory'])
    verify_source_contract(profile, payload, manifest, revision)
    transaction = Path(profile['state']) / 'source-transactions' / revision
    transaction.mkdir(parents=True, mode=0o700)
    receipt_path = transaction / 'receipt.json'
    previous_profile = transaction / 'previous-profile.json'
    previous_profile.write_bytes(profile_path.read_bytes())
    trees = []
    for role, service in profile['native_services'].items():
        backend = Path(service['backend'])
        trees.append(stage_tree(backend, 'src', Path(payload) / 'src', revision, role + '-src'))
        trees.append(stage_tree(backend, 'dist/src', Path(payload) / 'dist-src', revision, role + '-dist'))
    native.validate_native(profile, profile['native_services']['api']['source_sha256'])
    receipt = {
        'revision': revision, 'status': 'prepared', 'profile_path': str(profile_path),
        'previous_profile': str(previous_profile), 'source_profile_sha256': hashlib.sha256(profile_path.read_bytes()).hexdigest(),
        'manifest': manifest, 'trees': trees, 'backup': backup,
        'resume_timer_was_active': subprocess.run(['systemctl', '--user', 'is-active', '--quiet', TIMER],
                                                    capture_output=True).returncode == 0,
        'activation_started': False,
    }
    # Compute the exact profile replacement now and retain both byte forms for recovery.
    updated = json.loads(profile_path.read_text())
    for service in updated['native_services'].values():
        service['source_sha256'] = manifest['backend_source_sha256']
        service['allowed_source_differences'] = []
        backend = Path(service['backend'])
        prefix = str(backend / 'dist/src') + '/'
        updated['native_file_sha256'] = {
            path: expected for path, expected in updated['native_file_sha256'].items()
            if not path.startswith(prefix)
        }
        for path in (Path(payload) / 'dist-src').rglob('*'):
            if path.is_file():
                live_path = backend / 'dist/src' / path.relative_to(Path(payload) / 'dist-src')
                updated['native_file_sha256'][str(live_path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    candidate_profile = json.dumps(updated, indent=2) + '\n'
    receipt['candidate_profile_sha256'] = hashlib.sha256(candidate_profile.encode()).hexdigest()
    receipt['candidate_profile'] = candidate_profile
    native.save(receipt_path, receipt)
    for directory in {Path(e['live']).parent for e in trees} | {transaction}:
        native.run(['/usr/bin/sync', '-f', str(directory)])
    try:
        if receipt['resume_timer_was_active']:
            native.run(['systemctl', '--user', 'stop', TIMER])
        receipt['activation_started'] = True
        receipt['status'] = 'activating'
        native.save(receipt_path, receipt)
        native.run(['systemctl', '--user', 'stop', *UNITS])
        receiver.assert_current_main(profile, revision)
        for entry in trees:
            native.exchange(Path(entry['live']), Path(entry['swap']))
        write_atomic(profile_path, candidate_profile.encode())
        native.validate_native(updated, manifest['backend_source_sha256'])
        started_ms = time.time() * 1000
        start_services(updated)
        deadline = time.monotonic() + 60
        while True:
            try:
                native.ready(updated, started_ms)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        if receipt['resume_timer_was_active']:
            native.run(['systemctl', '--user', 'start', TIMER])
        receipt['status'] = 'deployed'
        receipt['deployed_at'] = datetime.now(timezone.utc).isoformat()
        receipt['candidate_profile'] = None
        native.save(receipt_path, receipt)
    except BaseException:
        recover(receipt_path)
        raise
    return {'status': 'deployed', 'revision': revision, 'receipt': str(receipt_path)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['install', 'activate', 'preflight', 'apply', 'recover', 'recover-all'])
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--revision')
    parser.add_argument('--payload', type=Path)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())
    if args.action == 'install':
        print(json.dumps(install_path(args.profile, profile)))
        return
    assert args.action == 'recover-all' or re.fullmatch(r'[0-9a-f]{40}', args.revision or '')
    if args.action == 'activate':
        assert args.payload and args.payload.is_dir()
        print(json.dumps(run_systemd_transaction(args.profile, args.revision, args.payload)))
        return
    state = Path(profile['state'])
    with (state / 'source.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'recover-all':
            for receipt in sorted((state / 'source-transactions').glob('*/receipt.json')):
                recover(receipt, restart=False)
            return
        transaction = state / 'source-transactions' / args.revision
        receipt_path = transaction / 'receipt.json'
        if args.action == 'recover':
            recover(receipt_path)
            return
        if args.action == 'preflight':
            assert args.payload and args.payload.is_dir()
            receiver = native.load_receiver(profile)
            qualify(profile, args.revision, receiver)
            manifest = json.loads((args.payload / 'manifest.json').read_text())
            assert manifest['source_commit'] == args.revision
            native.validate_native(profile, profile['native_services']['api']['source_sha256'])
            native.service_pids()
            native.ready(profile, 0)
            native.check_backup(profile['backup_directory'])
            expected = verify_source_contract(profile, args.payload, manifest, args.revision)
            assert expected == manifest['backend_source_sha256']
            print(json.dumps({'status': 'preflight-passed', 'revision': args.revision,
                              'source_tree_sha256': manifest['source_tree_sha256'],
                              'dist_tree_sha256': manifest['dist_tree_sha256']}))
            return
        assert args.action == 'apply'
        assert args.payload and args.payload.is_dir()
        receiver = native.load_receiver(profile)
        qualify(profile, args.revision, receiver)
        manifest = json.loads((args.payload / 'manifest.json').read_text())
        assert manifest['source_commit'] == args.revision
        if receipt_path.exists():
            previous = json.loads(receipt_path.read_text())
            assert previous['status'] == 'deployed', 'Inspect the retained source transaction before retrying'
            for role, service in profile['native_services'].items():
                assert tree_hash(Path(service['backend']) / 'src') == manifest['source_tree_sha256']
                assert tree_hash(Path(service['backend']) / 'dist/src') == manifest['dist_tree_sha256']
            native.ready(profile, 0)
            print(json.dumps({'status': 'already-deployed', 'revision': args.revision}))
            return
        result = activate(args.profile, profile, args.payload, manifest, receiver)
        print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        try:
            diagnostic = Path('/srv/apps/backline-native/deploy/state') / (
                'native-source-runtime-diagnostic-' + str(os.getpid()) + '.txt')
            fd = os.open(diagnostic, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(traceback.format_exc())
        except OSError:
            pass
        print('Native source admission or activation failed; inspect the private host transaction', file=sys.stderr)
        sys.exit(1)
