import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from bridge import selfbind  # noqa: E402
from bridge.store import BridgeError  # noqa: E402
import install_skill  # noqa: E402

CLAUDE = '11111111-1111-4111-8111-111111111111'
CODEX = '22222222-2222-4222-8222-222222222222'


class Identify(unittest.TestCase):
    def test_codex_thread_wins(self):
        self.assertEqual(selfbind.identify({'CODEX_THREAD_ID': CODEX}, [1], []), ('codex', CODEX))

    def test_claude_found_through_parent_chain(self):
        entries = [{'pid': 50, 'sessionId': 'other'}, {'pid': 30, 'sessionId': CLAUDE}]
        self.assertEqual(selfbind.identify({}, [99, 40, 30, 1], entries), ('claude', CLAUDE))

    def test_nearest_ancestor_is_used(self):
        entries = [{'pid': 1, 'sessionId': 'outer'}, {'pid': 30, 'sessionId': CLAUDE}]
        self.assertEqual(selfbind.identify({}, [99, 30, 1], entries)[1], CLAUDE)

    def test_unrelated_claude_is_never_picked(self):
        with self.assertRaises(BridgeError):
            selfbind.identify({}, [99, 40, 1], [{'pid': 30, 'sessionId': CLAUDE}])

    def test_ancestors_of_this_process(self):
        chain = selfbind.ancestors()
        self.assertEqual(chain[0], __import__('os').getpid())
        self.assertGreater(len(chain), 1)


def held(alias, native, tool='claude'):
    return {'id': f'{tool}:{native}', 'alias': alias, 'tool': tool, 'native_id': native,
            'project': 'p', 'generation': 'g', 'enabled': True}


OTHER = '33333333-3333-4333-8333-333333333333'
NOT_RUNNING = {'state': 'unavailable', 'reason': 'claude_session_not_running'}


class ChooseAlias(unittest.TestCase):
    def choose(self, sessions, health=None, alias=None, takeover=False, tool='claude', native=CLAUDE):
        return selfbind.choose_alias(sessions, health or {}, tool, native, alias, takeover)

    def test_default_name_when_free(self):
        self.assertEqual(self.choose([]), ('claude', None))
        self.assertEqual(self.choose([], tool='codex', native=CODEX), ('codex', None))

    def test_existing_binding_is_kept(self):
        self.assertEqual(self.choose([held('claude-2', CLAUDE)]), ('claude-2', None))

    def test_running_holder_is_never_displaced(self):
        self.assertEqual(self.choose([held('claude', OTHER)]), ('claude-2', None))
        self.assertEqual(self.choose([held('claude', OTHER), held('claude-2', '4' * 8)]), ('claude-3', None))

    def test_unknown_health_counts_as_running(self):
        health = {'claude:' + OTHER: {'state': 'unavailable', 'reason': 'claude_version_unqualified'}}
        self.assertEqual(self.choose([held('claude', OTHER)], health), ('claude-2', None))

    def test_stopped_holder_frees_the_name(self):
        self.assertEqual(self.choose([held('claude', OTHER)], {'claude:' + OTHER: NOT_RUNNING}), ('claude', 'claude'))

    def test_explicit_name_in_use_is_refused_unless_takeover(self):
        with self.assertRaises(BridgeError):
            self.choose([held('review', OTHER)], alias='review')
        self.assertEqual(self.choose([held('review', OTHER)], alias='review', takeover=True), ('review', 'review'))

    def test_takeover_of_default_name(self):
        self.assertEqual(self.choose([held('claude', OTHER), held('claude-2', CLAUDE)], takeover=True),
                         ('claude', 'claude'))
        self.assertEqual(self.choose([held('claude', OTHER), held('claude-2', CLAUDE)], alias='claude', takeover=True),
                         ('claude', 'claude'))


class BindSelf(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / 'state'
        self.state.mkdir()
        (self.state / 'network.json').write_text(json.dumps({'label': 'node-a'}), encoding='utf8')
        self.calls = []
        self.sessions, self.health = [], {}

    def call(self, state, route, body):
        self.calls.append((route, body))
        if route == '/local-sessions':
            return self.sessions
        if route == '/health':
            return {'endpoint_health': self.health}
        return {'generation': 'g1'} if route == '/bind' else {'scope': 'session-only'}

    def routes(self):
        return [c[0] for c in self.calls if c[0] not in ('/local-sessions', '/health')]

    def test_binds_then_grants_own_session(self):
        r = selfbind.bind_self(self.state, 'claude3', call=self.call, identity=('claude', CLAUDE))
        self.assertEqual(self.routes(), ['/bind', '/grant'])
        bind = dict(self.calls)['/bind']
        self.assertEqual((bind['tool'], bind['native_id'], bind['alias'], bind['actor']),
                         ('claude', CLAUDE, 'claude3', 'claude:' + CLAUDE))
        self.assertEqual(bind['project'], selfbind.default_project())
        client = Path(r['client_directory'])
        self.assertEqual(client.name, 'agentbridge-client')
        self.assertNotIn(self.state.resolve(), client.parents)
        self.assertEqual(dict(self.calls)['/grant']['directory'], str(client))
        self.assertEqual(r['address'], 'node-a/claude3')
        self.assertIn('--session ' + CLAUDE, r['command_prefix'])

    def test_default_name_and_release_of_stopped_holder(self):
        self.sessions = [held('claude', OTHER)]
        self.health = {'claude:' + OTHER: NOT_RUNNING}
        r = selfbind.bind_self(self.state, call=self.call, identity=('claude', CLAUDE))
        self.assertEqual(self.routes(), ['/unbind', '/bind', '/grant'])
        self.assertEqual(dict(self.calls)['/unbind']['identity'], 'claude')
        self.assertEqual((r['address'], r['released_from_other_conversation']), ('node-a/claude', 'claude'))

    def test_explicit_project(self):
        selfbind.bind_self(self.state, 'c', project='p2', call=self.call, identity=('claude', CLAUDE))
        self.assertEqual(dict(self.calls)['/bind']['project'], 'p2')

    def test_bad_alias_rejected_before_any_call(self):
        for alias in ('', 'a/b', '-x', 'x' * 33, 'a b'):
            with self.assertRaises(BridgeError):
                selfbind.bind_self(self.state, alias, call=self.call, identity=('claude', CLAUDE))
        self.assertEqual(self.calls, [])

    def test_failed_bind_grants_nothing(self):
        def refuse(state, route, body):
            if route in ('/local-sessions', '/health'):
                return self.call(state, route, body)
            self.calls.append((route, body))
            raise BridgeError('alias already bound; unbind/rename explicitly')
        with self.assertRaises(BridgeError):
            selfbind.bind_self(self.state, 'taken', call=refuse, identity=('claude', CLAUDE))
        self.assertEqual(self.routes(), ['/bind'])


class Skill(unittest.TestCase):
    def test_render_fills_every_placeholder(self):
        with tempfile.TemporaryDirectory() as d:
            text = install_skill.render(Path(d, 'state'), python='/x/python')
        self.assertNotIn('{{', text)
        self.assertIn('/x/python', text)
        self.assertTrue(text.startswith('---\nname: agentbridge\n'))

    def test_install_is_idempotent_and_backs_up_changes(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(install_skill.install('one', [d])[0]['changed'])
            self.assertFalse(install_skill.install('one', [d])[0]['changed'])
            install_skill.install('two', [d])
            folder = Path(d, 'agentbridge')
            self.assertEqual((folder / 'SKILL.md').read_text(encoding='utf8'), 'two')
            self.assertEqual([p.read_text(encoding='utf8') for p in folder.glob('SKILL.md.bak-*')], ['one'])


if __name__ == '__main__':
    unittest.main()
