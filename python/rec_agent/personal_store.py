"""SQLite persistence shared by the local runtime and personal memory policy."""
import json
import uuid

from rec_agent.timeutil import to_utc, to_utc_iso, utc_now


class PersonalStoreMixin:
    def init_personal(self):
        with self._conn() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT,
                    session_id TEXT, task_type TEXT, state TEXT, goal TEXT,
                    phase_data TEXT, pending TEXT, deadline_at TEXT, updated_at TEXT);
                CREATE TABLE IF NOT EXISTS run_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, event_json TEXT);
                CREATE TABLE IF NOT EXISTS memories (
                    memory_id TEXT PRIMARY KEY, user_id TEXT, tenant_id TEXT,
                    memory_type TEXT, content TEXT, source TEXT, confidence REAL,
                    status TEXT, created_at TEXT, updated_at TEXT, expires_at TEXT,
                    evidence_ref TEXT);
                CREATE INDEX IF NOT EXISTS idx_memory_owner ON memories(tenant_id,user_id,status);
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY, user_id TEXT, tenant_id TEXT,
                    data TEXT);
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY, session_id TEXT, role TEXT,
                    content TEXT, created_at TEXT, response TEXT);
            ''')

    def create_run(self, run_id, tenant_id, user_id, task_type, goal, deadline_at, session_id=None):
        with self._conn() as c:
            c.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                      (run_id, tenant_id, user_id, session_id, task_type, 'received', goal,
                       '{}', '[]', to_utc_iso(deadline_at), to_utc_iso(utc_now())))

    def get_run(self, run_id):
        with self._conn() as c:
            r = c.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in ('phase_data', 'pending'):
            d[k] = json.loads(d[k])
        return d

    def run_event(self, run_id, kind, **data):
        event = dict(kind=kind, run_id=run_id, time=to_utc_iso(utc_now()), **data)
        with self._conn() as c:
            c.execute('INSERT INTO run_events(run_id,event_json) VALUES(?,?)',
                      (run_id, json.dumps(event, ensure_ascii=False)))
        from rec_agent.progress import publish_progress
        publish_progress(self, event)

    def run_events(self, run_id):
        with self._conn() as c:
            return [json.loads(r[0]) for r in c.execute(
                'SELECT event_json FROM run_events WHERE run_id=? ORDER BY id', (run_id,))]

    def list_memories(self, user_id, tenant_id='t_demo', memory_type=None, keyword=None,
                      status='active', now=None):
        with self._conn() as c:
            rows = c.execute('SELECT * FROM memories WHERE user_id=? AND tenant_id=? ORDER BY created_at,memory_id',
                             (user_id, tenant_id)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['content'] = json.loads(d['content'])
            if status and d['status'] != status:
                continue
            if d['expires_at'] and to_utc(d['expires_at']) <= (now or utc_now()):
                continue
            if memory_type and d['memory_type'] != memory_type:
                continue
            if keyword and keyword.casefold() not in json.dumps(d['content'], ensure_ascii=False).casefold():
                continue
            out.append(d)
        return out

    def get_memory(self, user_id, tenant_id, memory_id):
        with self._conn() as c:
            r = c.execute('SELECT * FROM memories WHERE user_id=? AND tenant_id=? AND memory_id=?',
                          (user_id, tenant_id, memory_id)).fetchone()
        if r:
            d = dict(r)
            d['content'] = json.loads(d['content'])
            return d

    def memory_status(self, user_id, tenant_id, memory_id, status):
        with self._conn() as c:
            r = c.execute('UPDATE memories SET status=?,updated_at=? WHERE user_id=? AND tenant_id=? AND memory_id=?',
                          (status, to_utc_iso(utc_now()), user_id, tenant_id, memory_id))
            return bool(r.rowcount)

    def insert_memory(self, user_id, tenant_id, proposal):
        mid = 'mem_' + uuid.uuid4().hex
        now = to_utc_iso(utc_now())
        with self._conn() as c:
            c.execute('INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                      (mid, user_id, tenant_id, proposal['memory_type'],
                       json.dumps(proposal['content'], ensure_ascii=False), proposal['source'],
                       proposal.get('confidence', 1), 'active', now, now,
                       proposal.get('expires_at'), proposal.get('evidence_ref')))
        return self.get_memory(user_id, tenant_id, mid)

    def get_session(self, session_id, user_id, tenant_id):
        with self._conn() as c:
            r = c.execute('SELECT * FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        if r and (r['user_id'] != user_id or r['tenant_id'] != tenant_id):
            raise PermissionError('session_owner_mismatch')
        return json.loads(r['data']) if r else {}

    def save_session(self, session_id, user_id, tenant_id, data):
        self.get_session(session_id, user_id, tenant_id)
        with self._conn() as c:
            c.execute('INSERT INTO sessions VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET data=excluded.data',
                      (session_id, user_id, tenant_id, json.dumps(data, ensure_ascii=False)))

    def session_messages(self, session_id):
        with self._conn() as c:
            return [dict(r) for r in c.execute('SELECT * FROM messages WHERE session_id=? ORDER BY rowid', (session_id,))]

    def list_sessions(self, user_id, tenant_id):
        with self._conn() as c:
            rows = c.execute('SELECT * FROM sessions WHERE user_id=? AND tenant_id=? ORDER BY rowid DESC LIMIT 50',
                             (user_id, tenant_id)).fetchall()
        return [{'session_id': r['session_id'], **json.loads(r['data'])} for r in rows]

    def save_message(self, message_id, session_id, role, content, response=None):
        with self._conn() as c:
            c.execute('INSERT INTO messages VALUES(?,?,?,?,?,?)',
                      (message_id, session_id, role, content, to_utc_iso(utc_now()),
                       json.dumps(response, ensure_ascii=False) if response else None))
