import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from bridge import selfbind  # noqa: E402
from bridge.store import BridgeError, Store  # noqa: E402
from unittest.mock import patch  # noqa: E402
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


OTHER = '33333333-3333-4333-8333-333333333333'
THIRD = '44444444-4444-4444-8444-444444444444'


class ChooseAlias(unittest.TestCase):
    """Name choice alone; status_of says whether a holder is running, stopped or unknown."""

    def choose(self, sessions, states=None, alias=None, takeover=False, tool='claude', native=CLAUDE):
        states = states or {}
        return selfbind.choose_alias(sessions, lambda s: (states.get(s['native_id'], 'running'), 1000.0),
                                     tool, native, alias, takeover)

    def held(self, alias, native, tool='claude'):
        return {'id': f'{tool}:{native}', 'alias': alias, 'tool': tool, 'native_id': native, 'enabled': True}

    def test_default_name_when_free(self):
        self.assertEqual(self.choose([]), ('bind', 'claude', None))
        self.assertEqual(self.choose([], tool='codex', native=CODEX), ('bind', 'codex', None))

    def test_existing_binding_is_kept(self):
        self.assertEqual(self.choose([self.held('claude-2', CLAUDE)])[:2], ('bind', 'claude-2'))

    def test_running_holder_gets_a_numbered_neighbour(self):
        self.assertEqual(self.choose([self.held('claude', OTHER)]), ('bind', 'claude-2', None))
        self.assertEqual(self.choose([self.held('claude', OTHER), self.held('claude-2', THIRD)])[:2], ('bind', 'claude-3'))

    def test_stopped_holder_frees_the_name(self):
        holder = self.held('claude', OTHER)
        self.assertEqual(self.choose([holder], {OTHER: 'stopped'}), ('bind', 'claude', holder))

    def test_unknown_holder_asks_the_person(self):
        kind, details = self.choose([self.held('codex', OTHER, 'codex')], {OTHER: 'unknown'}, tool='codex', native=CODEX)
        self.assertEqual(kind, 'ask')
        self.assertEqual((details['name'], details['suggested_alias'], details['holder_last_activity']),
                         ('codex', 'codex-2', 1000.0))

    def test_explicit_name_in_use_is_refused_unless_takeover(self):
        holder = self.held('review', OTHER)
        with self.assertRaises(BridgeError):
            self.choose([holder], alias='review')
        self.assertEqual(self.choose([holder], alias='review', takeover=True), ('bind', 'review', holder))

    def test_takeover_moves_the_default_name_here(self):
        holder = self.held('claude', OTHER)
        self.assertEqual(self.choose([holder, self.held('claude-2', CLAUDE)], takeover=True), ('bind', 'claude', holder))


class BindHere(unittest.TestCase):
    """The Agent side with a real Store: the unique-alias rule is exercised, not mocked."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / 'ledger.sqlite')
        self.grants = []
        self.states = {}
        self.live = {CLAUDE, OTHER, THIRD}
        patches = [patch.object(selfbind, 'holder_status',
                                lambda s: (self.states.get(s['native_id'], 'running'), None)),
                   patch.object(selfbind.adapters, 'claude_metadata', self.metadata)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    metadata_pid = 1

    def metadata(self, native):
        if native not in self.live:
            raise BridgeError('bound Claude conversation is not running')
        return {'pid': self.metadata_pid, 'native': native}

    def bind(self, native=CLAUDE, **extra):
        body = {'tool': 'claude', 'native_id': native, 'directory': str(self.tmp / native[:4] / 'agentbridge-client')} | extra
        return selfbind.bind_here(self.store, body, self.grants.append)

    def names(self):
        return {s['native_id']: (s['alias'], bool(s['enabled'])) for s in self.store.sessions()}

    def test_first_use_takes_the_default_name_and_opts_in(self):
        r = self.bind()
        self.assertEqual((r['alias'], r['room_mode']), ('claude', 'auto'))
        self.assertEqual(self.grants[0]['identity'], 'claude:' + CLAUDE)

    def test_stopped_holder_is_released_and_its_name_reused(self):
        self.bind(OTHER)
        self.states[OTHER] = 'stopped'
        r = self.bind(CLAUDE)
        self.assertEqual((r['alias'], r['released_from_other_conversation']), ('claude', 'claude'))
        self.assertEqual(self.names()[CLAUDE], ('claude', True))
        self.assertEqual(self.names()[OTHER][1], False)
        self.assertTrue(self.names()[OTHER][0].startswith('claude.old.'))

    def test_a_name_left_by_an_unbound_conversation_is_reusable(self):
        self.bind(OTHER)
        self.store.unbind('claude')
        self.assertEqual(self.bind(CLAUDE)['alias'], 'claude')

    def test_takeover_of_a_running_holder(self):
        self.bind(OTHER)
        self.assertEqual(self.bind(CLAUDE)['alias'], 'claude-2')
        r = self.bind(CLAUDE, alias='claude', takeover=True)
        self.assertEqual(r['alias'], 'claude')
        self.assertEqual(self.names()[OTHER][1], False)

    def test_failed_check_changes_nothing(self):
        self.bind(OTHER)
        self.states[OTHER] = 'stopped'
        self.live.discard(CLAUDE)
        before = self.names()
        with self.assertRaises(BridgeError):
            self.bind(CLAUDE)
        self.assertEqual(self.names(), before)
        self.assertEqual(len(self.grants), 1)

    def test_holder_that_changed_meanwhile_is_not_released(self):
        self.bind(OTHER)
        self.states[OTHER] = 'stopped'
        real_bind = self.store.bind

        def racing_bind(tool, native, *args, **kwargs):
            if native == CLAUDE and not getattr(racing_bind, 'done', False):
                racing_bind.done = True
                real_bind('claude', OTHER, 'claude', 'agentbridge-m0', {'pid': 2})  # reopened meanwhile
                self.states[OTHER] = 'running'
            return real_bind(tool, native, *args, **kwargs)
        with patch.object(self.store, 'bind', racing_bind):
            r = self.bind(CLAUDE)
        # The release was refused (name_changed); the second look sees it running and leaves it.
        self.assertEqual(r['alias'], 'claude-2')
        self.assertEqual(self.names()[OTHER], ('claude', True))

    def test_unknown_holder_returns_a_choice_and_changes_nothing(self):
        self.bind(OTHER)
        self.states[OTHER] = 'unknown'
        before = self.names()
        r = self.bind(CLAUDE)
        self.assertTrue(r['needs_choice'])
        self.assertEqual(r['suggested_alias'], 'claude-2')
        self.assertEqual(self.names(), before)

    def test_mode_is_kept_and_can_be_changed(self):
        self.bind(room_mode='read')
        self.assertEqual(self.bind()['room_mode'], 'read')
        self.assertEqual(self.bind(room_mode='off')['room_mode'], 'off')
        self.assertEqual(self.bind()['room_mode'], 'off')         # re-running to recover the prefix keeps 'off'
        self.assertEqual(self.bind(room_mode='auto')['room_mode'], 'auto')

    def test_off_survives_unbind_and_takeover(self):
        self.bind(room_mode='off')
        self.store.unbind('claude')
        self.assertEqual(self.bind()['room_mode'], 'off')
        self.bind(OTHER, alias='claude', takeover=True)                 # another conversation takes the name
        again = self.bind()
        self.assertEqual((again['alias'], again['room_mode']), ('claude-2', 'off'))

    def test_restarted_claude_keeps_its_generation(self):
        first = self.bind()
        self.metadata_pid = 99
        again = self.bind()
        self.assertEqual(again['generation'], first['generation'])
        stored = next(s for s in self.store.sessions() if s['native_id'] == CLAUDE)
        self.assertEqual(json.loads(stored['metadata'])['pid'], 99)

    def test_codex_wrapper_script_is_refused(self):
        wrapper = self.tmp / 'codex.cmd'
        wrapper.write_text('')
        with self.assertRaises(BridgeError):
            selfbind.bind_here(self.store, {'tool': 'codex', 'native_id': CODEX, 'cli': str(wrapper), 'codex_home': 'H',
                                            'directory': str(self.tmp / 'w' / 'agentbridge-client')}, self.grants.append)

    def test_never_chosen_mode_becomes_auto(self):
        self.store.bind('claude', CLAUDE, 'legacy', 'proj-x', {'pid': 1, 'native': CLAUDE})
        r = self.bind()
        self.assertEqual((r['alias'], r['room_mode']), ('legacy', 'auto'))

    def test_existing_binding_keeps_its_project_and_generation(self):
        legacy = self.store.bind('claude', CLAUDE, 'legacy', 'proj-x', {'pid': 1, 'native': CLAUDE})
        r = self.bind()
        self.assertEqual((r['project'], r['generation']), ('proj-x', legacy['generation']))

    def test_concurrent_first_binds_both_succeed(self):
        real_bind = self.store.bind
        def racing_bind(tool, native, alias, *args, **kwargs):
            if native == CLAUDE and not getattr(racing_bind, 'done', False):
                racing_bind.done = True
                real_bind('claude', OTHER, 'claude', 'agentbridge-m0', {'pid': 2})   # the other one wins
            return real_bind(tool, native, alias, *args, **kwargs)
        with patch.object(self.store, 'bind', racing_bind):
            self.assertEqual(self.bind(CLAUDE)['alias'], 'claude-2')

    def test_alias_with_trailing_newline_is_refused(self):
        with self.assertRaises(BridgeError):
            self.bind(alias='codex\n')

    def test_plain_bind_stays_out_of_rooms(self):
        self.store.bind('claude', OTHER, 'legacy', 'agentbridge-m0', {'pid': 1})
        self.assertEqual(next(s for s in self.store.sessions() if s['native_id'] == OTHER)['room_mode'], 'off')

    def test_codex_same_cli_keeps_generation(self):
        cli = self.tmp / 'codex.exe'
        cli.write_text('')
        body = {'tool': 'codex', 'cli': str(cli), 'codex_home': 'H', 'directory': str(self.tmp / 'c' / 'agentbridge-client')}
        first = selfbind.bind_here(self.store, body | {'native_id': CODEX}, self.grants.append)
        spelled = str(cli).upper() if Path(str(cli).upper()).is_file() else str(cli)
        again = selfbind.bind_here(self.store, body | {'native_id': CODEX, 'cli': spelled}, self.grants.append)
        self.assertEqual(first['generation'], again['generation'])
        updated = self.tmp / 'new' / 'codex.exe'                       # the app moved its CLI
        updated.parent.mkdir()
        updated.write_text('')
        cli.unlink()
        with patch.object(selfbind.adapters, 'verify_codex_cli', return_value='codex 9.9') as verify:
            moved = selfbind.bind_here(self.store, body | {'native_id': CODEX, 'cli': str(updated)}, self.grants.append)
        verify.assert_called_once()
        self.assertEqual(moved['generation'], first['generation'])

    def test_stale_bindings(self):
        self.bind(OTHER)
        self.states[OTHER] = 'stopped'
        self.assertEqual([s['alias'] for s in selfbind.stale_bindings(self.store)], ['claude'])


class BindSelf(unittest.TestCase):
    """The CLI side: identity detection and how the Agent's answer is presented."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / 'state'
        self.state.mkdir()
        (self.state / 'network.json').write_text(json.dumps({'label': 'node-a'}), encoding='utf8')
        self.calls = []
        self.answer = {'alias': 'claude', 'generation': 'g1', 'room_mode': 'auto'}

    def call(self, state, route, body):
        self.calls.append((route, body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def test_sends_one_request_and_builds_the_address(self):
        r = selfbind.bind_self(self.state, call=self.call, identity=('claude', CLAUDE))
        self.assertEqual([c[0] for c in self.calls], ['/bind-self'])
        body = self.calls[0][1]
        self.assertEqual((body['tool'], body['native_id'], body['alias'], body['takeover']), ('claude', CLAUDE, None, False))
        client = Path(r['client_directory'])
        self.assertEqual(client.name, 'agentbridge-client')
        self.assertNotIn(self.state.resolve(), client.parents)
        self.assertEqual(r['address'], 'node-a/claude')
        self.assertIn('--session ' + CLAUDE, r['command_prefix'])

    def test_choice_is_passed_through(self):
        self.answer = {'needs_choice': True, 'name': 'codex', 'suggested_alias': 'codex-2'}
        self.assertTrue(selfbind.bind_self(self.state, call=self.call, identity=('claude', CLAUDE))['needs_choice'])

    def test_old_agent_gets_a_clear_message(self):
        self.answer = BridgeError('unknown endpoint')
        with self.assertRaises(BridgeError) as caught:
            selfbind.bind_self(self.state, call=self.call, identity=('claude', CLAUDE))
        self.assertIn('restart', str(caught.exception))

    def test_bad_alias_rejected_before_any_call(self):
        for alias in ('', 'a/b', '-x', 'x' * 33, 'a b'):
            with self.assertRaises(BridgeError):
                selfbind.bind_self(self.state, alias, call=self.call, identity=('claude', CLAUDE))
        self.assertEqual(self.calls, [])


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
