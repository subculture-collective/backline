import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('native_receiver', Path(__file__).with_name('native-receiver.py'))
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)


class NativeReceiverQualificationTests(unittest.TestCase):
    def test_ignores_failures_outside_required_qualification_contexts(self):
        statuses = {name: 'success' for name in receiver.CHECKS}
        statuses['Backend CI / Qualify and deploy native dependencies (push)'] = 'failure'
        self.assertEqual(receiver.failed_required_checks(statuses), [])

    def test_reports_failed_required_contexts(self):
        statuses = {name: 'success' for name in receiver.CHECKS}
        statuses[receiver.CHECKS[0]] = 'error'
        self.assertEqual(receiver.failed_required_checks(statuses), [receiver.CHECKS[0]])


if __name__ == '__main__':
    unittest.main()
