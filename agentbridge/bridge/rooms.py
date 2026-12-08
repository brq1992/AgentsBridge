"""Hub rooms (M2): a post is sent once; every member receives it in one room-wide order.

Delivery reuses the M1 message pipeline: each member gets its own 'post' message (pull,
report, ack, expiry, pending limit) whose JSON body carries the room, sequence, sender and
whether that member is expected to reply. Only addressed members reply: an @-mention, @all,
or every post in a two-member room. The Hub, not the models, enforces the run of
consecutive AI posts and the posting rate.
"""
import hashlib
import json
import re
import time

from .store import BridgeError, uid

ROOM_OPS = ('post', 'rooms', 'room_create', 'room_add', 'room_leave', 'room_history')
CAPABILITY = 'rooms'
AUTO_LIMIT = 10
RATE_PER_MINUTE = 30
HISTORY_ON_JOIN = 20
MAX_MEMBERS = 16
POST_TTL = 86400
MAX_TEXT = 24576          # bytes; the JSON wrapper must still fit the 32 KiB message limit
HISTORY_BUDGET = 28000    # bytes of history in a join message
HISTORY_ITEM = 4000       # characters kept per history post
MENTION = re.compile(r'(?<![\w@./-])@([A-Za-z0-9][A-Za-z0-9_./-]{0,127})')
POST_ID = re.compile(r'[A-Za-z0-9_-]{1,96}')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY, name TEXT, project TEXT NOT NULL, created_by TEXT NOT NULL,
    created REAL NOT NULL, pair_key TEXT UNIQUE, auto_streak INTEGER NOT NULL DEFAULT 0,
    auto_limit INTEGER NOT NULL DEFAULT 10, last_seq INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS room_members (
    room_id TEXT NOT NULL, session_id TEXT NOT NULL, generation TEXT NOT NULL,
    joined_seq INTEGER NOT NULL, joined REAL NOT NULL, left_at REAL,
    PRIMARY KEY(room_id, session_id));
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, seq INTEGER NOT NULL, sender TEXT NOT NULL,
    sender_alias TEXT NOT NULL, origin TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
    fingerprint TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(room_id, seq));
'''


def short(alias):
    return alias.split('/', 1)[-1]


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Rooms:
    """Room operations bound to one HubStore; every method runs inside its RPC transaction."""

    def __init__(self, hub):
        self.hub = hub

    # ---- membership -------------------------------------------------------------------
    def capable(self, c, session):
        node = c.execute('SELECT capabilities FROM nodes WHERE id=?',
                         (json.loads(session['metadata'])['node_id'],)).fetchone()
        return bool(node) and CAPABILITY in json.loads(node['capabilities'] or '[]')

    def active(self, c, room_id):
        """Members whose binding is still the one that joined (same generation, enabled, node live)."""
        members = []
        for row in c.execute('SELECT * FROM room_members WHERE room_id=? AND left_at IS NULL ORDER BY joined',
                             (room_id,)).fetchall():
            try:
                s = self.hub._session(c, row['session_id'])
            except BridgeError:
                continue
            if s['generation'] == row['generation']:
                members.append(s)
        return members

    def mine(self, c, actor):
        return [dict(r) for r in c.execute('''SELECT r.* FROM rooms r JOIN room_members m ON m.room_id=r.id
            WHERE m.session_id=? AND m.generation=? AND m.left_at IS NULL AND r.closed=0 ORDER BY r.created''',
            (actor['id'], actor['generation'])).fetchall()]

    def resolve(self, c, actor, ref):
        if not isinstance(ref, str) or not ref:
            raise BridgeError('room ID or name required')
        rooms = self.mine(c, actor)
        exact = [r for r in rooms if r['id'] == ref]
        if exact:
            return exact[0]
        named = [r for r in rooms if r['name'] == ref]
        if len(named) == 1:
            return named[0]
        if not named:
            raise BridgeError('room_not_found: you are not a member of an open room ' + ref)
        raise BridgeError('room_ambiguous: several of your rooms are named ' + ref + '; use the room ID: '
                          + ', '.join(r['id'] for r in named))

    def describe(self, c, room, members=None):
        members = self.active(c, room['id']) if members is None else members
        return {'room': room['id'], 'name': room['name'], 'members': [m['alias'] for m in members],
                'auto_streak': room['auto_streak'], 'auto_limit': room['auto_limit'],
                'last_seq': room['last_seq'], 'closed': bool(room['closed'])}

    def target(self, c, actor, ref):
        s = self.hub._session(c, ref)
        if s['project'] != actor['project']:
            raise BridgeError('cross-project room membership denied')
        return s

    def create(self, c, actor, others, name=None, pair=False):
        if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 64
                                 or any(ord(ch) < 32 for ch in name)):
            raise BridgeError('room name must be 1-64 printable characters')
        members = {actor['id']: actor}
        for s in others:
            members.setdefault(s['id'], s)
        if len(members) < 2:
            raise BridgeError('a room needs at least one other member')
        if len(members) > MAX_MEMBERS:
            raise BridgeError(f'a room has at most {MAX_MEMBERS} members')
        room_id = uid('r')
        now = time.time()
        pair_key = '|'.join(sorted(members)) if pair else None
        c.execute('INSERT INTO rooms(id,name,project,created_by,created,pair_key,auto_limit) VALUES(?,?,?,?,?,?,?)',
                  (room_id, name, actor['project'], actor['id'], now, pair_key, AUTO_LIMIT))
        for s in members.values():
            c.execute('INSERT INTO room_members VALUES(?,?,?,?,?,NULL)', (room_id, s['id'], s['generation'], 0, now))
        return dict(c.execute('SELECT * FROM rooms WHERE id=?', (room_id,)).fetchone())

    def pair_room(self, c, actor, other):
        key = '|'.join(sorted((actor['id'], other['id'])))
        row = c.execute('SELECT * FROM rooms WHERE pair_key=? AND closed=0', (key,)).fetchone()
        if row:
            ids = {m['id'] for m in self.active(c, row['id'])}
            if ids == {actor['id'], other['id']}:
                return dict(row)
            # A member was rebound or left: retire the key; a fresh pair room follows.
            c.execute('UPDATE rooms SET pair_key=NULL WHERE id=?', (row['id'],))
        return self.create(c, actor, [other], pair=True)

    def group_room(self, c, actor):
        groups = [r for r in self.mine(c, actor) if len(self.active(c, r['id'])) >= 3]
        if len(groups) == 1:
            return groups[0]
        if not groups:
            raise BridgeError('room_not_found: you are in no room with three or more members; use --to or --room')
        raise BridgeError('room_ambiguous: you are in several group rooms; pass --room with one of: '
                          + ', '.join(f"{r['id']} ({r['name'] or '-'})" for r in groups))

    # ---- RPC operations ---------------------------------------------------------------
    def rpc(self, c, op, actor, args):
        return getattr(self, 'op_' + op)(c, actor, args)

    def op_rooms(self, c, actor, args):
        return [self.describe(c, r) for r in self.mine(c, actor)]

    def op_room_create(self, c, actor, args):
        refs = args.get('members')
        if not isinstance(refs, list) or not refs:
            raise BridgeError('room-create needs at least one --with member')
        room = self.create(c, actor, [self.target(c, actor, r) for r in refs], args.get('name'))
        return self.describe(c, room)

    def op_room_leave(self, c, actor, args):
        room = self.resolve(c, actor, args.get('room'))
        c.execute('UPDATE room_members SET left_at=? WHERE room_id=? AND session_id=?',
                  (time.time(), room['id'], actor['id']))
        if len(self.active(c, room['id'])) < 2:
            c.execute('UPDATE rooms SET closed=1,pair_key=NULL WHERE id=?', (room['id'],))
        room = dict(c.execute('SELECT * FROM rooms WHERE id=?', (room['id'],)).fetchone())
        return self.describe(c, room) | {'left': True}

    def history(self, c, room, last):
        rows = c.execute('SELECT seq,sender_alias,origin,body,created FROM posts WHERE room_id=? ORDER BY seq DESC LIMIT ?',
                         (room['id'], last)).fetchall()
        return [{'seq': r['seq'], 'from': r['sender_alias'], 'origin': r['origin'], 'text': r['body'],
                 'created': r['created']} for r in reversed(rows)]

    def op_room_history(self, c, actor, args):
        room = self.resolve(c, actor, args.get('room'))
        last = args.get('last', HISTORY_ON_JOIN)
        if not isinstance(last, int) or not 1 <= last <= 50:
            raise BridgeError('--last must be 1-50')
        return self.describe(c, room) | {'posts': self.history(c, room, last)}

    def op_room_add(self, c, actor, args):
        room = self.resolve(c, actor, args.get('room'))
        member = self.target(c, actor, args.get('member'))
        members = self.active(c, room['id'])
        if any(m['id'] == member['id'] for m in members):
            return self.describe(c, room, members) | {'already_member': True}
        if len(members) >= MAX_MEMBERS:
            raise BridgeError(f'a room has at most {MAX_MEMBERS} members')
        c.execute('''INSERT INTO room_members VALUES(?,?,?,?,?,NULL)
            ON CONFLICT(room_id,session_id) DO UPDATE SET generation=excluded.generation,
            joined_seq=excluded.joined_seq,joined=excluded.joined,left_at=NULL''',
                  (room['id'], member['id'], member['generation'], room['last_seq'], time.time()))
        c.execute('UPDATE rooms SET pair_key=NULL WHERE id=?', (room['id'],))
        members = self.active(c, room['id'])
        history = []
        used = 0
        for item in reversed(self.history(c, room, HISTORY_ON_JOIN)):
            item = {k: item[k] for k in ('seq', 'from', 'text')} | {'text': item['text'][:HISTORY_ITEM]}
            size = len(json.dumps(item, ensure_ascii=False).encode('utf8'))
            if used + size > HISTORY_BUDGET:
                break
            history.insert(0, item)
            used += size
        body = json.dumps({'room': room['id'], 'name': room['name'], 'event': 'joined',
                           'added_by': actor['alias'], 'reply': False,
                           'members': [m['alias'] for m in members], 'history': history}, ensure_ascii=False)
        sent, skipped = self._deliver(c, actor, member, body, uid('j'))
        return self.describe(c, room, members) | {'added': member['alias'], 'history_sent': len(history) if sent else 0,
                                                    'skipped': [skipped] if skipped else []}

    def _deliver(self, c, sender, receiver, body, mid):
        if not self.capable(c, receiver):
            return None, {'to': receiver['alias'], 'reason': 'node_without_rooms'}
        try:
            return self.hub._insert(c, sender, receiver, body, 'post', False, POST_TTL, mid), None
        except BridgeError as e:
            # Checked before any write: one unreachable member must not block the room.
            return None, {'to': receiver['alias'], 'reason': str(e)}

    def op_post(self, c, actor, args):
        pid, text, origin = args.get('message_id'), args.get('body'), args.get('origin', 'ai')
        if not isinstance(pid, str) or not POST_ID.fullmatch(pid):
            raise BridgeError('post ID must be 1-96 ASCII letters, digits, underscore or hyphen')
        if not isinstance(text, str) or not text.strip() or len(text.encode('utf8')) > MAX_TEXT:
            raise BridgeError(f'post text must be non-empty and at most {MAX_TEXT} UTF-8 bytes')
        if origin not in ('human', 'ai'):
            raise BridgeError('origin must be human or ai')
        fingerprint = _hash(json.dumps([actor['id'], actor['generation'], args.get('to'), args.get('room'),
                                        text, origin], ensure_ascii=False))
        old = c.execute('SELECT fingerprint,result FROM posts WHERE id=?', (pid,)).fetchone()
        if old:
            if old['fingerprint'] != fingerprint:
                raise BridgeError('post ID reused with different payload')
            return json.loads(old['result'])
        if args.get('to'):
            room = self.pair_room(c, actor, self.target(c, actor, args['to']))
        elif args.get('room'):
            room = self.resolve(c, actor, args['room'])
        else:
            room = self.group_room(c, actor)
        members = self.active(c, room['id'])
        if not any(m['id'] == actor['id'] for m in members):
            raise BridgeError('room_not_member: this binding is not a current member of the room')
        now = time.time()
        recent = c.execute('SELECT count(*) FROM posts WHERE room_id=? AND created>?', (room['id'], now - 60)).fetchone()[0]
        if recent >= RATE_PER_MINUTE:
            raise BridgeError(f'room_rate_limit: at most {RATE_PER_MINUTE} posts per minute in a room')
        if origin == 'ai' and room['auto_streak'] >= room['auto_limit']:
            raise BridgeError(f"room_auto_limit: {room['auto_limit']} automatic posts in a row; a person must "
                              'post (--from-user) before automatic replies continue')
        others = [m for m in members if m['id'] != actor['id']]
        addressed, unmatched = set(), []
        for token in dict.fromkeys(MENTION.findall(text)):
            if token.lower() == 'all':
                addressed |= {m['id'] for m in others}
                continue
            match = [m for m in members if m['alias'] == token] or [m for m in members if short(m['alias']) == token]
            if len(match) > 1:
                raise BridgeError('mention_ambiguous: @' + token + ' matches ' + ', '.join(m['alias'] for m in match)
                                  + '; write the full address')
            if match:
                addressed.add(match[0]['id'])
            else:
                unmatched.append(token)
        seq = room['last_seq'] + 1
        roster = [m['alias'] for m in members]
        delivered, skipped = [], []
        for m in others:
            reply = len(members) == 2 or m['id'] in addressed
            body = json.dumps({'room': room['id'], 'name': room['name'], 'seq': seq, 'from': actor['alias'],
                               'origin': origin, 'reply': reply, 'members': roster, 'text': text}, ensure_ascii=False)
            sent, skip = self._deliver(c, actor, m, body, pid + '-' + _hash(m['id'])[:10])
            if sent:
                delivered.append({'to': m['alias'], 'message_id': sent['id'], 'reply': reply})
            else:
                skipped.append(skip)
        streak = room['auto_streak'] + 1 if origin == 'ai' else 0
        c.execute('UPDATE rooms SET last_seq=?,auto_streak=? WHERE id=?', (seq, streak, room['id']))
        result = {'id': pid, 'delivery': 'accepted', 'room': room['id'], 'name': room['name'], 'seq': seq,
                  'delivered_to': delivered, 'skipped': skipped, 'unmatched_mentions': unmatched,
                  'auto_streak': streak, 'auto_limit': room['auto_limit']}
        c.execute('INSERT INTO posts VALUES(?,?,?,?,?,?,?,?,?,?)',
                  (pid, room['id'], seq, actor['id'], actor['alias'], origin, text, now, fingerprint,
                   json.dumps(result, ensure_ascii=False)))
        return result
