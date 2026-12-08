"""bind-self: bind the calling conversation without the user looking up UUID, tool or project.

Run from inside the conversation's own shell by its AI, at the user's request, with the
Agent's administrator state (like bind/grant-client). Identity is never guessed:
  - Codex: CODEX_THREAD_ID of the calling process.
  - Claude: the live registry entry (~/.claude/sessions/<pid>.json) whose pid is an ancestor of
    this process; discover_claude() has already checked the recorded process start time.
Only the caller's own binding is created. The Agent (bind_here) picks the name, releases a
stopped holder or, with --takeover, a named one, and binds in one transaction; when it cannot
tell whether another conversation still uses the name it returns needs_choice instead.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from . import adapters
from .store import ROOM_MODES, BridgeError

DEFAULT_PROJECT = 'agentbridge-m0'
ALIAS = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}')
PACKAGE = Path(__file__).resolve().parents[1]


def ancestors(pid=None):
    """PIDs from this process up to the root, nearest first (the process itself included)."""
    pid = os.getpid() if pid is None else pid
    parents = _parent_table()
    chain, seen = [], set()
    while pid and pid not in seen:
        chain.append(pid)
        seen.add(pid)
        pid = parents.get(pid)
    return chain


def _parent_table():
    if os.name == 'nt':
        return _windows_parents()
    out = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, check=True).stdout
    table = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = int(parts[1])
    return table


def _windows_parents():
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
                    ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_size_t),
                    ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
                    ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', wintypes.LONG),
                    ('dwFlags', wintypes.DWORD), ('szExeFile', ctypes.c_wchar * 260)]
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, wintypes.HANDLE(-1).value):
        raise BridgeError('cannot list processes to identify the calling conversation')
    table = {}
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            table[e.th32ProcessID] = e.th32ParentProcessID
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return table


def identify(environ=None, chain=None, entries=None):
    """(tool, native_uuid) of the calling conversation, or BridgeError. Never guesses."""
    environ = os.environ if environ is None else environ
    thread = environ.get('CODEX_THREAD_ID')
    if thread:
        return 'codex', thread
    chain = ancestors() if chain is None else chain
    entries = adapters.discover_claude() if entries is None else entries
    for pid in chain:
        found = [e for e in entries if e.get('pid') == pid]
        if found:
            return 'claude', found[0]['sessionId']
    raise BridgeError('cannot identify the calling conversation: run bind-self from the Claude or Codex '
                      'conversation itself (no CODEX_THREAD_ID and no live Claude registry entry for '
                      'any parent process)')


def default_project():
    site = PACKAGE / 'site.json'
    if site.is_file():
        value = json.loads(site.read_text(encoding='utf-8-sig')).get('project')
        if value:
            return value
    return DEFAULT_PROJECT


def default_client_directory(state, tool, native):
    """One folder per conversation, outside the private state and outside any repository."""
    return Path(state).resolve().parent / 'clients' / f'{tool}-{native[:8]}' / 'agentbridge-client'


STALE_CODEX_SECONDS = 86400


def holder_status(session):
    """('running' | 'stopped' | 'unknown', last activity or None) of a local binding."""
    meta = json.loads(session['metadata'])
    if session['tool'] == 'claude':
        return adapters.claude_liveness(session['native_id'], meta), None
    # A Codex thread has no process to check; only its last activity is known.
    return 'unknown', adapters.codex_last_activity(meta.get('codex_home') or '', session['native_id'])


def choose_alias(sessions, status_of, tool, native, alias=None, takeover=False):
    """('bind', alias, release_or_None) or ('ask', details). Never displaces a running
    conversation without takeover; asks when it cannot tell whether the holder is in use."""
    live = [s for s in sessions if s['enabled']]
    mine = next((s for s in live if s['tool'] == tool and s['native_id'] == native), None)
    if alias is None and mine and not takeover:
        return 'bind', mine['alias'], None
    base = alias or tool

    def holder(name):
        return next((s for s in live if s['alias'] == name), None)

    def next_free():
        for n in range(2, 100):
            name = f'{base}-{n}'
            h = holder(name)
            if h is None or h is mine:
                return name, None
            if status_of(h)[0] == 'stopped':
                return name, h
        raise BridgeError('no free name; pass --alias')

    h = holder(base)
    if h is None or h is mine:
        return 'bind', base, None
    state, last = status_of(h)
    if takeover or state == 'stopped':
        return 'bind', base, h
    if state == 'unknown':
        suggestion, _ = next_free()
        return 'ask', {'name': base, 'held_by_tool': h['tool'], 'holder_last_activity': last,
                       'suggested_alias': suggestion,
                       'choices': [f'bind-self --alias {base} --takeover', f'bind-self --alias {suggestion}']}
    if alias is not None:
        raise BridgeError(f'alias_in_use: {base} belongs to another running conversation; '
                          'choose another name or pass --takeover')
    name, release = next_free()
    return 'bind', name, release


def bind_here(store, b, grant):
    """Agent side of bind-self: choose the name, release a holder and bind in one store
    transaction, then grant the session client. A failed check changes nothing; a failed
    grant (after the bind committed) is repaired by running bind-self again."""
    tool, native = b.get('tool'), b.get('native_id')
    if tool not in ('claude', 'codex'):
        raise BridgeError('unsupported tool')
    native = str(uuid.UUID(native))
    alias = b.get('alias')
    if alias is not None and not ALIAS.fullmatch(alias):
        raise BridgeError('alias must be 1-32 letters, digits, _ or -, starting with a letter or digit')
    mode = b.get('room_mode')
    if mode is not None and mode not in ROOM_MODES:
        raise BridgeError('room mode must be one of ' + ', '.join(ROOM_MODES))
    for attempt in range(3):
        sessions = store.sessions()
        decision = choose_alias(sessions, holder_status, tool, native, alias, bool(b.get('takeover')))
        if decision[0] == 'ask':
            return {'needs_choice': True} | decision[1]
        _, chosen, release = decision
        own = next((s for s in sessions if s['tool'] == tool and s['native_id'] == native), None)
        mine = own if own and own['enabled'] else None
        metadata = _metadata(store, tool, native, mine, b)
        if mode is None:
            # Running /agentbridge is this conversation's opt-in; a mode it chose earlier
            # (including 'off', and also before an unbind or takeover) is kept; only
            # "never chosen" becomes 'auto'.
            mode = own['room_mode'] if own and own['room_mode_chosen'] else 'auto'
        # A binding this conversation had keeps its project unless one is asked for explicitly.
        project = b.get('project') or (own['project'] if own else default_project())
        try:
            session = store.bind(tool, native, chosen, project, metadata, room_mode=mode,
                                 release=(release['id'], release['generation']) if release else None)
            break
        except BridgeError as e:
            # Another conversation took the name between our look and our bind: look again.
            if not str(e).startswith(('alias already bound', 'name_changed')) or attempt == 2 or alias:
                raise
    grant({'identity': session['id'], 'directory': b['directory'], 'reader_sid': None})
    result = {'alias': chosen, 'generation': session['generation'], 'room_mode': session['room_mode'],
              'project': session['project']}
    if release:
        result['released_from_other_conversation'] = release['alias']
    return result


def _metadata(store, tool, native, mine, b):
    """Endpoint metadata for the caller. When only the endpoint moved (a restarted Claude
    process, an updated Codex CLI) it is renewed in place, as refresh-claude / refresh-codex
    do, so the generation, client and rooms survive."""
    if tool == 'claude':
        metadata = adapters.claude_metadata(native)       # the caller must be live; checked before any change
        if mine and json.loads(mine['metadata']) != metadata:
            store.refresh_endpoint(mine['id'], mine['generation'], metadata)
        return metadata
    cli = b.get('cli')
    if not cli or not Path(cli).is_file():
        raise BridgeError('codex CLI not found')
    if Path(cli).name.lower() not in adapters.CODEX_NAMES:
        # A .cmd/.ps1 wrapper would pass peer text through a shell.
        raise BridgeError('codex CLI must be the codex executable itself, not a wrapper script')
    metadata = {'cli': str(Path(cli).resolve()), 'codex_home': b.get('codex_home')}
    old = json.loads(mine['metadata']) if mine else {}
    if old.get('codex_home') != metadata['codex_home']:
        return metadata
    if old.get('cli') and Path(old['cli']).resolve() == Path(cli).resolve():
        return old                                        # same CLI: keep the generation and rooms
    if old.get('cli'):
        # The app updated its CLI (the old path may be gone): check it like refresh-codex.
        adapters.verify_codex_cli(metadata['cli'])
        store.refresh_endpoint(mine['id'], mine['generation'], metadata)
    return metadata


def stale_bindings(store, now=None):
    """Bindings that look abandoned: Claude not running (or replaced), Codex idle for a day."""
    now = now or time.time()
    found = []
    for s in store.sessions():
        if not s['enabled']:
            continue
        state, last = holder_status(s)
        if state == 'stopped' or (s['tool'] == 'codex' and last is not None and now - last > STALE_CODEX_SECONDS):
            found.append({'alias': s['alias'], 'tool': s['tool'], 'status': state,
                          'idle_hours': round((now - last) / 3600, 1) if last else None})
    return found


def command_prefix(client, tool, native):
    python = Path(getattr(sys, '_base_executable', sys.executable)).as_posix()
    launcher = (PACKAGE / 'agentbridge.py').as_posix()
    return f'"{python}" "{launcher}" --state "{Path(client).as_posix()}" --tool {tool} --session {native}'


def bind_self(state, alias=None, project=None, client_directory=None, takeover=False, room_mode=None,
              call=None, identity=None):
    if alias is not None and not ALIAS.fullmatch(alias):
        raise BridgeError('alias must be 1-32 letters, digits, _ or -, starting with a letter or digit')
    if call is None:
        from .cli import call
    tool, native = identity or identify()
    client = (Path(client_directory).resolve() if client_directory
              else default_client_directory(state, tool, native))
    body = {'actor': f'{tool}:{native}', 'context': {'cli_pid': os.getpid()}, 'tool': tool, 'native_id': native,
            'alias': alias, 'takeover': takeover, 'project': project,
            'room_mode': room_mode, 'directory': str(client)}
    if tool == 'codex':
        body.update(cli=shutil.which('codex'),
                    codex_home=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
        if not body['cli']:
            raise BridgeError('codex CLI not found on PATH')
    try:
        bound = call(state, '/bind-self', body)
    except BridgeError as e:
        if str(e) == 'unknown endpoint':
            raise BridgeError('the running Agent predates bind-self; restart it from this package first') from e
        raise
    if bound.get('needs_choice'):
        return bound
    network = Path(state) / 'network.json'
    label = json.loads(network.read_text(encoding='utf8')).get('label') if network.is_file() else None
    result = {'address': f"{label}/{bound['alias']}" if label else bound['alias'], 'tool': tool, 'session': native,
              'project': bound.get('project'), 'generation': bound.get('generation'), 'room_mode': bound.get('room_mode'),
              'client_directory': str(client), 'command_prefix': command_prefix(client, tool, native)}
    if bound.get('released_from_other_conversation'):
        result['released_from_other_conversation'] = bound['released_from_other_conversation']
    return result
