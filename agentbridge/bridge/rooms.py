"""Hub rooms (M2): a post is sent once; every member receives it in one room-wide order.

Delivery reuses the M1 message pipeline: each member gets its own 'post' message (pull,
report, ack, expiry) whose JSON body carries the room, sequence, sender and whether that
member is expected to reply. Only addressed members reply: an @-mention, @all, or every post
in a two-member room. A binding takes part only if its own conversation opted in
(room_mode 'read' or 'auto'). The Hub, not the models, enforces the run of consecutive AI
posts, the posting rate and every size limit.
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
HISTORY_MAX = 50
MAX_MEMBERS = 16
POST_TTL = 86400
MAX_TEXT = 24576          # bytes of post text
MAX_COPY = 32768          # bytes of one delivered copy (the M1 message body limit)
HISTORY_BUDGET = 28000    # bytes of history in one join message or room-history answer
HISTORY_ITEM = 1300       # JSON bytes kept per post in a list, so 20 posts fit HISTORY_BUDGET
# ASCII-only look-behind: '请@codex' and '（@codex）' mention, an address like 'user@example.com' does not.
MENTION = re.compile(r'(?<![A-Za-z0-9_@./-])@([A-Za-z0-9][A-Za-z0-9_./-]{0,127})', re.ASCII)
POST_ID = re.compile(r'[A-Za-z0-9_-]{1,96}')
ROOM_NAME = re.compile(r'[\w.-]{1,64}')   # letters (any script), digits, _ . -; nothing that can fake a header

SCHEMA = '''
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY, name TEXT, project TEXT NOT NULL, created_by TEXT NOT NULL,
    created REAL NOT NULL, pair_key TEXT UNIQUE, auto_streak INTEGER NOT NULL DEFAULT 0,
    auto_limit INTEGER NOT NULL DEFAULT 10, last_seq INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS room_members (
    room_id TEXT NOT NULL, session_id TEXT NOT NULL, generation TEXT NOT NULL,
    joined_seq INTEGER NOT NULL, delivered_seq INTEGER NOT NULL, failed_reported INTEGER NOT NULL DEFAULT 0,
    joined REAL NOT NULL, left_at REAL,
    PRIMARY KEY(room_id, session_id));
CREATE TABLE IF NOT EXISTS posts (
    sender TEXT NOT NULL, id TEXT NOT NULL, room_id TEXT NOT NULL, seq INTEGER NOT NULL,
    sender_alias TEXT NOT NULL, origin TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
    fingerprint TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(sender, id), UNIQUE(room_id, seq));
'''


def short(alias):
    return alias.split('/', 1)[-1]


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode('utf8'))


def clip_json(text, limit):
    """Longest prefix of text whose JSON-escaped UTF-8 size is at most limit bytes."""
    if _size(text) <= limit:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _size(text[:mid]) <= limit:
            low = mid
        else:
            high = mid - 1
    return text[:low]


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
                members.append(s | {'joined_seq': row['joined_seq'], 'delivered_seq': row['delivered_seq'],
                                    'failed_reported': row['failed_reported']})
        return members

    def mine(self, c, actor, include_closed=False):
        return [dict(r) for r in c.execute('''SELECT r.* FROM rooms r JOIN room_members m ON m.room_id=r.id
            WHERE m.session_id=? AND m.generation=? AND m.left_at IS NULL AND (r.closed=0 OR ?) ORDER BY r.created''',
            (actor['id'], actor['generation'], include_closed)).fetchall()]

    def resolve(self, c, actor, ref, include_closed=False):
        """A room the actor is a current member of. include_closed lets a member still read a
        room that closed because the others left or re-bound."""
        if not isinstance(ref, str) or not ref:
            raise BridgeError('room ID or name required')
        rooms = self.mine(c, actor, include_closed)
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

    @staticmethod
    def require_rooms(session, who='this conversation'):
        if session.get('room_mode', 'off') == 'off':
            raise BridgeError(f"rooms_off: {who} ({session['alias']}) has not joined rooms; its own "
                              'conversation must run /agentbridge first')

    def target(self, c, actor, ref):
        s = self.hub._session(c, ref)
        if s['project'] != actor['project']:
            raise BridgeError('cross-project room membership denied')
        self.require_rooms(s, 'the other conversation')
        return s

    def add_member(self, c, room_id, s, joined_seq, now):
        c.execute('''INSERT INTO room_members(room_id,session_id,generation,joined_seq,delivered_seq,failed_reported,joined)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(room_id,session_id) DO UPDATE SET generation=excluded.generation,
            joined_seq=excluded.joined_seq,delivered_seq=excluded.delivered_seq,
            failed_reported=excluded.failed_reported,joined=excluded.joined,left_at=NULL''',
                  (room_id, s['id'], s['generation'], joined_seq, joined_seq, self.failed_copies(c, room_id, s['id']), now))

    def failed_copies(self, c, room_id, session_id):
        """Copies of this room's posts that this member will never receive (expired or blocked)."""
        c.execute("""UPDATE messages SET delivery='expired' WHERE receiver=? AND kind='post' AND received_at IS NULL
            AND expires<=? AND delivery IN ('accepted','dispatched','submitted','delivery_uncertain')""",
                  (session_id, time.time()))
        return c.execute("""SELECT count(*) FROM messages WHERE receiver=? AND kind='post'
            AND delivery IN ('expired','blocked') AND json_extract(body,'$.room')=?
            AND json_extract(body,'$.seq') IS NOT NULL""", (session_id, room_id)).fetchone()[0]

    def create(self, c, actor, others, name=None, pair=False):
        if name is not None and (not isinstance(name, str) or not ROOM_NAME.fullmatch(name) or name.startswith('r_')):
            raise BridgeError('room name must be 1-64 letters, digits, _ . or - and not start with r_')
        self.require_rooms(actor)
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
            self.add_member(c, room_id, s, 0, now)
        return dict(c.execute('SELECT * FROM rooms WHERE id=?', (room_id,)).fetchone())

    def pair_room(self, c, actor, other):
        key = '|'.join(sorted((actor['id'], other['id'])))
        row = c.execute('SELECT * FROM rooms WHERE pair_key=? AND closed=0', (key,)).fetchone()
        if row:
            ids = {m['id'] for m in self.active(c, row['id'])}
            if ids == {actor['id'], other['id']}:
                return dict(row)
            # A member was rebound or left: retire the key (closing the room if it is now
            # empty); a fresh pair room follows.
            c.execute('UPDATE rooms SET pair_key=NULL,closed=? WHERE id=?', (int(len(ids) < 2), row['id']))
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
        listed = []
        for r in self.mine(c, actor):
            members = self.active(c, r['id'])
            if len(members) < 2:
                # Everyone else left or re-bound: close it so dead rooms do not pile up.
                c.execute('UPDATE rooms SET closed=1,pair_key=NULL WHERE id=?', (r['id'],))
                continue
            listed.append(self.describe(c, r, members))
        return listed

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

    def history(self, c, room, last, since=0, seq=None):
        """Newest posts (oldest first) after `since`, within HISTORY_BUDGET bytes. A list clips
        each post to HISTORY_ITEM characters (marked 'clipped'); seq= returns that one post whole
        (at most MAX_TEXT, far below the frame limit)."""
        if seq is not None:
            row = c.execute('SELECT seq,sender_alias,origin,body FROM posts WHERE room_id=? AND seq=? AND seq>?',
                            (room['id'], seq, since)).fetchone()
            return ([{'seq': row['seq'], 'from': row['sender_alias'], 'origin': row['origin'], 'text': row['body']}]
                    if row else []), False
        rows = c.execute('''SELECT seq,sender_alias,origin,body FROM posts WHERE room_id=? AND seq>?
            ORDER BY seq DESC LIMIT ?''', (room['id'], since, last)).fetchall()
        items, used, truncated = [], 0, False
        for r in rows:
            text = clip_json(r['body'], HISTORY_ITEM)
            item = {'seq': r['seq'], 'from': r['sender_alias'], 'origin': r['origin'], 'text': text}
            if text != r['body']:
                item['clipped'] = True
            size = _size(item)
            if used + size > HISTORY_BUDGET:
                truncated = True
                break
            items.insert(0, item)
            used += size
        return items, truncated

    def visible_from(self, member):
        """A member sees the posts it was given on joining and everything after."""
        return max(0, member['joined_seq'] - HISTORY_ON_JOIN)

    def op_room_history(self, c, actor, args):
        room = self.resolve(c, actor, args.get('room'), include_closed=True)
        last, seq = args.get('last', HISTORY_ON_JOIN), args.get('seq')
        if not isinstance(last, int) or not 1 <= last <= HISTORY_MAX:
            raise BridgeError(f'--last must be 1-{HISTORY_MAX}')
        if seq is not None and (not isinstance(seq, int) or seq < 1):
            raise BridgeError('--seq must be a positive post number')
        self.require_rooms(actor)
        me = next(m for m in self.active(c, room['id']) if m['id'] == actor['id'])
        posts, truncated = self.history(c, room, last, self.visible_from(me), seq)
        return self.describe(c, room) | {'posts': posts, 'truncated': truncated}

    def op_room_add(self, c, actor, args):
        self.require_rooms(actor)
        room = self.resolve(c, actor, args.get('room'))
        member = self.target(c, actor, args.get('member'))
        members = self.active(c, room['id'])
        if any(m['id'] == member['id'] for m in members):
            return self.describe(c, room, members) | {'already_member': True}
        if len(members) >= MAX_MEMBERS:
            raise BridgeError(f'a room has at most {MAX_MEMBERS} members')
        self.add_member(c, room['id'], member, room['last_seq'], time.time())
        c.execute('UPDATE rooms SET pair_key=NULL WHERE id=?', (room['id'],))
        members = self.active(c, room['id'])
        history, _ = self.history(c, room, HISTORY_ON_JOIN)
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

    def addressed(self, text, members, others):
        ids, unmatched = set(), []
        for token in dict.fromkeys(t.rstrip('./-') for t in MENTION.findall(text)):
            if not token:
                continue
            if token.lower() == 'all':
                ids |= {m['id'] for m in others}
                continue
            key = token.lower()
            match = ([m for m in members if m['alias'].lower() == key]
                     or [m for m in members if short(m['alias']).lower() == key])
            if len(match) > 1:
                raise BridgeError('mention_ambiguous: @' + token + ' matches ' + ', '.join(m['alias'] for m in match)
                                  + '; write the full address')
            if match:
                ids.add(match[0]['id'])
            else:
                unmatched.append(token)
        return ids, unmatched

    def op_post(self, c, actor, args):
        pid, text, origin = args.get('message_id'), args.get('body'), args.get('origin', 'ai')
        if not isinstance(pid, str) or not POST_ID.fullmatch(pid):
            raise BridgeError('post ID must be 1-96 ASCII letters, digits, underscore or hyphen')
        if not isinstance(text, str) or not text.strip() or len(text.encode('utf8')) > MAX_TEXT:
            raise BridgeError(f'post text must be non-empty and at most {MAX_TEXT} UTF-8 bytes')
        if origin not in ('human', 'ai'):
            raise BridgeError('origin must be human or ai')
        self.require_rooms(actor)
        fingerprint = _hash(json.dumps([args.get('to'), args.get('room'), text, origin], ensure_ascii=False))
        old = c.execute('SELECT fingerprint,result FROM posts WHERE sender=? AND id=?', (actor['id'], pid)).fetchone()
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
        others = [m for m in members if m['id'] != actor['id']]
        if not others:
            raise BridgeError('room_empty: no other current member (they left or re-bound); '
                              'use --to <address> or add members again')
        now = time.time()
        recent = c.execute('SELECT count(*) FROM posts WHERE room_id=? AND created>?', (room['id'], now - 60)).fetchone()[0]
        if recent >= RATE_PER_MINUTE:
            raise BridgeError(f'room_rate_limit: at most {RATE_PER_MINUTE} posts per minute in a room')
        # One full @all round always fits, whatever the room size.
        limit = max(room['auto_limit'], len(others))
        if origin == 'ai' and room['auto_streak'] >= limit:
            raise BridgeError(f'room_auto_limit: {limit} automatic posts in a row; a person must '
                              'post (--from-user) before automatic replies continue')
        addressed, unmatched = self.addressed(text, members, others)
        seq = room['last_seq'] + 1
        roster = [m['alias'] for m in members]
        copies = []
        failed = {m['id']: self.failed_copies(c, room['id'], m['id']) for m in others}
        for m in others:
            reply = (len(members) == 2 or m['id'] in addressed) and m.get('room_mode') == 'auto'
            gap = c.execute('SELECT count(*) FROM posts WHERE room_id=? AND seq>? AND sender!=?',
                            (room['id'], m['delivered_seq'], m['id'])).fetchone()[0]
            body = json.dumps({'room': room['id'], 'name': room['name'], 'seq': seq, 'from': actor['alias'],
                               'origin': origin, 'reply': reply, 'members': roster,
                               'missed': gap + max(0, failed[m['id']] - m['failed_reported']),
                               'text': text}, ensure_ascii=False)
            if len(body.encode('utf8')) > MAX_COPY:
                raise BridgeError('post_too_large: with the room header the text exceeds the message limit; '
                                  'shorten it or split it (control characters count six bytes each)')
            copies.append((m, reply, body))
        delivered, skipped = [], []
        for m, reply, body in copies:
            if m.get('room_mode') == 'off':
                skipped.append({'to': m['alias'], 'reason': 'rooms_off'})
                continue
            # The whole post ID goes into the hash: IDs sharing a long prefix stay distinct.
            sent, skip = self._deliver(c, actor, m, body, pid[:60] + '-' + _hash(actor['id'] + '|' + m['id'] + '|' + pid)[:20])
            if sent:
                delivered.append({'to': m['alias'], 'message_id': sent['id'], 'reply': reply})
                c.execute('UPDATE room_members SET delivered_seq=?,failed_reported=? WHERE room_id=? AND session_id=?',
                          (seq, failed[m['id']], room['id'], m['id']))
            else:
                skipped.append(skip)
        streak = room['auto_streak'] + 1 if origin == 'ai' else 0
        c.execute('UPDATE rooms SET last_seq=?,auto_streak=? WHERE id=?', (seq, streak, room['id']))
        result = {'id': pid, 'delivery': 'accepted', 'room': room['id'], 'name': room['name'], 'seq': seq,
                  'delivered_to': delivered, 'skipped': skipped, 'unmatched_mentions': unmatched,
                  'auto_streak': streak, 'auto_limit': limit}
        c.execute('INSERT INTO posts VALUES(?,?,?,?,?,?,?,?,?,?)',
                  (actor['id'], pid, room['id'], seq, actor['alias'], origin, text, now, fingerprint,
                   json.dumps(result, ensure_ascii=False)))
        return result
