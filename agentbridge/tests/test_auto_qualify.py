"""The Agent approves a new Claude runtime version by itself after the structural check."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from bridge import adapters

PIPE = '\\\\.\\pipe\\LOCAL\\cc-msg-' + 'a' * 32


@unittest.skipUnless(os.name == 'nt', 'Windows process identity')
class AutoQualifyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registry_dir = self.root / 'sessions'
        self.registry_dir.mkdir()
        self.state = self.root / 'state'
        self.state.mkdir()
        original = adapters.discover_claude
        discovery = patch('bridge.adapters.discover_claude', lambda: original(self.registry_dir))
        discovery.start()
        self.addCleanup(discovery.stop)
        adapters.configure(self.state)

    def tearDown(self):
        adapters.configure(None)
        self.temp.cleanup()

    def session(self, version='9.9.9', protocol=1):
        pid, native = os.getpid(), str(uuid.uuid4())
        start = adapters.process_start(pid)
        entry = {'sessionId': native, 'pid': pid, 'procStart': start, 'version': version, 'pidDomain': 'test',
                 'peerProtocol': protocol, 'messagingSocketPath': PIPE}
        (self.registry_dir / f'{pid}.json').write_text(json.dumps(entry))
        (self.registry_dir / f'{pid}.test.key').write_text(json.dumps({'procStartFt': start, 'pidDomain': 'test', 'peerToken': 'k'}))
        meta = {'registry': str(self.registry_dir / f'{pid}.json'), 'pid': pid, 'procStart': start,
                'version': version, 'messagingSocketPath': PIPE}
        return {'native_id': native, 'metadata': json.dumps(meta)}

    def record(self):
        path = self.state / adapters.QUALIFIED_FILE
        return json.loads(path.read_text(encoding='utf8')) if path.exists() else None

    def rejected(self, session):
        with self.assertRaises(adapters.EndpointError) as caught:
            adapters.claude_preflight(session)
        self.assertEqual(caught.exception.code, 'claude_version_unqualified')
        return caught.exception.hint

    def test_new_version_passing_the_check_is_approved_and_recorded(self):
        self.assertEqual(adapters.claude_preflight(self.session()), (PIPE, 'k'))
        self.assertEqual(self.record()['auto_versions'], ['9.9.9'])
        self.assertIn('9.9.9', adapters.qualified_versions())

    def test_failed_structure_check_stays_blocked_and_records_nothing(self):
        hint = self.rejected(self.session(protocol=2))
        self.assertIn('structural check failed', hint)
        self.assertIsNone(self.record())

    def test_switched_off_keeps_the_manual_gate(self):
        (self.state / adapters.QUALIFIED_FILE).write_text(json.dumps({'auto': False}))
        self.assertIn('automatic approval is off', self.rejected(self.session()))
        self.assertNotIn('auto_versions', self.record())

    def test_unusual_version_strings_are_not_approved_automatically(self):
        for version in ('9.9.9-beta', '99.{build}', '9'):
            self.assertIn('plain release number', self.rejected(self.session(version=version)))
        self.assertIsNone(self.record())

    def test_without_state_directory_nothing_is_approved(self):
        adapters.configure(None)
        self.assertIn('off', self.rejected(self.session()))

    def test_existing_manual_approvals_and_switch_are_kept(self):
        (self.state / adapters.QUALIFIED_FILE).write_text(json.dumps({'versions': ['1.0.0'], 'note': 'x'}))
        adapters.claude_preflight(self.session())
        data = self.record()
        self.assertEqual((data['versions'], data['auto_versions']), (['1.0.0'], ['9.9.9']))
        self.assertTrue(adapters.auto_qualify_enabled())

    def test_bom_file_is_read_and_unreadable_files_are_left_alone(self):
        path = self.state / adapters.QUALIFIED_FILE
        path.write_text('\ufeff' + json.dumps({'auto': False, 'versions': ['1.2.3']}), encoding='utf8')
        self.assertIn('automatic approval is off', self.rejected(self.session()))
        self.assertIn('1.2.3', adapters.qualified_versions())
        for content in ('{not json', '["9.9.9"]'):
            path.write_text(content, encoding='utf8')
            self.assertIn('cannot be read', self.rejected(self.session()))
            self.assertFalse(adapters.auto_qualify_enabled())
            self.assertEqual(path.read_text(encoding='utf8'), content)    # never overwritten

    def test_only_true_or_absent_means_on(self):
        (self.state / adapters.QUALIFIED_FILE).write_text(json.dumps({'auto': 0}))
        self.assertIn('automatic approval is off', self.rejected(self.session()))

    def test_non_ascii_digits_are_not_a_plain_release_number(self):
        self.assertIn('plain release number', self.rejected(self.session(version='\u0662.\u0661.\u0663')))

    def test_unreadable_session_files_give_a_fixed_hint_without_paths(self):
        secret = '/'.join(['C:', 'Users', 'someone', '.claude', 'sessions', '1.json'])
        with patch('bridge.adapters.claude_structure', side_effect=FileNotFoundError(2, 'gone', secret)):
            hint = self.rejected(self.session())
        self.assertIn('session files could not be read', hint)
        self.assertNotIn('someone', hint)

    def test_failed_save_is_a_reason_not_an_exception(self):
        with patch('bridge.adapters.save_qualified', side_effect=PermissionError(13, 'denied', 'x.tmp')):
            self.assertIn('could not record the approval', self.rejected(self.session()))

    def test_failed_version_is_not_rescanned_every_pass(self):
        session = self.session(protocol=2)
        self.rejected(session)
        with patch('bridge.adapters.discover_claude', side_effect=AssertionError('rescanned')):
            self.assertIn('structural check failed', self.rejected(session))
        adapters.reset_auto_failures()
        (self.registry_dir / f'{os.getpid()}.json').write_text(json.dumps(
            json.loads((self.registry_dir / f'{os.getpid()}.json').read_text()) | {'peerProtocol': 1}))
        adapters.claude_preflight(session)                     # checked again after the reset: now approved


if __name__ == '__main__':
    unittest.main()
