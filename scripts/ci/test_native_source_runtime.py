import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('native_source', Path(__file__).with_name('native-source-runtime.py'))
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)


class NativeSourceRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.backend = self.root / 'backend'
        (self.backend / 'src').mkdir(parents=True)
        (self.backend / 'src/app.ts').write_text('old source')
        (self.backend / 'dist/src').mkdir(parents=True)
        (self.backend / 'dist/src/app.js').write_text('old compiled')
        self.transaction = self.root / 'transaction'
        self.transaction.mkdir()
        self.profile_path = self.root / 'profile.json'
        self.profile = {'state': str(self.root), 'api_ready_url': 'http://127.0.0.1:3001/health/ready',
                        'native_services': {'api': {'source_sha256': {}}}}
        self.previous_profile = json.dumps(self.profile).encode()
        self.profile_path.write_bytes(self.previous_profile)
        self.trees = []
        for name, live in [('src', self.backend / 'src'), ('dist', self.backend / 'dist/src')]:
            staged = live.parent / ('.candidate-' + name)
            staged.mkdir()
            (staged / ('app.ts' if name == 'src' else 'app.js')).write_text('new source' if name == 'src' else 'new compiled')
            self.trees.append({'live': str(live), 'swap': str(staged),
                               'source_tree_sha256': source.tree_hash(live),
                               'candidate_tree_sha256': source.tree_hash(staged)})
        self.previous_path = self.transaction / 'previous-profile.json'
        self.previous_path.write_bytes(self.previous_profile)
        self.candidate_profile = json.dumps({'version': 'new'})
        source.write_atomic(self.profile_path, self.candidate_profile.encode())
        self.receipt = self.transaction / 'receipt.json'
        self.journal = {
            'revision': 'a' * 40, 'status': 'activating', 'profile_path': str(self.profile_path),
            'previous_profile': str(self.previous_path),
            'source_profile_sha256': hashlib.sha256(self.previous_profile).hexdigest(),
            'candidate_profile_sha256': hashlib.sha256(self.candidate_profile.encode()).hexdigest(),
            'trees': self.trees, 'activation_started': True, 'resume_timer_was_active': False,
        }
        source.native.save(self.receipt, self.journal)

    def activate_tree(self, entry):
        source.native.exchange(Path(entry['live']), Path(entry['swap']))

    def test_recovery_restores_source_and_dist_after_partial_swap(self):
        self.activate_tree(self.trees[0])
        with patch.object(source.native, 'run'), patch.object(source.native, 'ready'), \
                patch.object(source.native, 'validate_native'), \
                patch.object(source, 'start_services'):
            source.recover(self.receipt)
        self.assertEqual((self.backend / 'src/app.ts').read_text(), 'old source')
        self.assertEqual((self.backend / 'dist/src/app.js').read_text(), 'old compiled')
        self.assertEqual(self.profile_path.read_bytes(), self.previous_profile)
        self.assertEqual(json.loads(self.receipt.read_text())['status'], 'rolled-back')

    def test_recovery_is_idempotent(self):
        for entry in self.trees:
            self.activate_tree(entry)
        with patch.object(source.native, 'run'), patch.object(source.native, 'ready'), \
                patch.object(source.native, 'validate_native'), \
                patch.object(source, 'start_services'):
            source.recover(self.receipt)
        with patch.object(source.native, 'run') as run:
            source.recover(self.receipt)
        run.assert_not_called()
        self.assertEqual((self.backend / 'src/app.ts').read_text(), 'old source')

    def test_unknown_source_bytes_do_not_claim_recovery(self):
        (self.backend / 'src/app.ts').write_text('unrecognized')
        with self.assertRaises(AssertionError):
            source.rollback(self.receipt, restart=False)
        self.assertNotEqual(json.loads(self.receipt.read_text())['status'], 'rolled-back')

    def test_tree_hash_rejects_symlinks(self):
        link = self.backend / 'src/link.ts'
        link.symlink_to(self.backend / 'src/app.ts')
        with self.assertRaises(AssertionError):
            source.tree_hash(self.backend / 'src')

    def test_boot_recovery_is_required_before_both_native_services(self):
        profile = {'profile_path': '/srv/apps/backline-native/deploy/profile.json'}
        files = source.recovery_files(profile, '/usr/local/lib/fleet-deploy/backline-native/source-a/native-source-runtime.py')
        unit = files[Path.home() / '.config/systemd/user/backline-native-source-recovery.service'].decode()
        self.assertIn('recover-all --profile /srv/apps/backline-native/deploy/profile.json', unit)
        for path, body in files.items():
            if path.name.endswith('60-native-source-recovery.conf'):
                self.assertIn('Requires=backline-native-source-recovery.service', body.decode())


if __name__ == '__main__':
    unittest.main()
