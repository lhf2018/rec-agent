"""Owner-bound event ledger; legacy feedback is a projection of this ledger."""
import hashlib
import json
import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rec_agent.timeutil import to_utc, to_utc_iso, utc_now

EventType = Literal['impression', 'click', 'select', 'favorite', 'unfavorite', 'dislike',
                    'not_interested', 'dismiss', 'order', 'consume', 'rating', 'correction',
                    'repeat_purchase', 'undo']


class UserEvent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    event_type: EventType
    event_id: str | None = Field(None, max_length=100)
    user_id: str
    tenant_id: str = 't_demo'
    session_id: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    merchant_id: str | None = None
    product_id: str | None = None
    event_time: str | None = None
    context: dict = Field(default_factory=dict)
    source: Literal['web', 'user_manual', 'feedback', 'simulator', 'legacy'] = 'user_manual'
    metadata: dict = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1, max_length=200)
    learn: bool = True


class LearningSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    learning_enabled: bool = True
    personalization_enabled: bool = True


class PreferenceAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['confirm', 'reject', 'delete', 'correct', 'relearn']
    value: str | None = Field(None, max_length=100)


class BehaviorService:
    def __init__(self, catalog, store, settings, clock=utc_now):
        self.catalog, self.store, self.settings, self.clock = catalog, store, settings, clock

    def owner(self, uid, tid):
        u = self.catalog.get_user(uid)
        if not u or u.tenant_id != tid:
            raise PermissionError('user_not_found')

    def settings_for(self, uid, tid):
        self.owner(uid, tid)
        with self.store._conn() as c:
            r = c.execute('SELECT data FROM learning_settings WHERE user_id=? AND tenant_id=?', (uid, tid)).fetchone()
        return LearningSettings.model_validate_json(r[0]) if r else LearningSettings()

    def set_settings(self, uid, tid, body):
        self.owner(uid, tid)
        with self.store._conn() as c:
            c.execute('INSERT INTO learning_settings VALUES(?,?,?) ON CONFLICT(tenant_id,user_id) DO UPDATE SET data=excluded.data',
                      (tid, uid, body.model_dump_json()))
        return body.model_dump()

    def events(self, uid, tid, *, start=None, end=None, event_type=None, active_only=False):
        self.owner(uid, tid)
        if any(v is not None and to_utc(v) is None for v in (start, end)):
            raise ValueError('invalid_time_range')
        if start and end and to_utc(start) > to_utc(end):
            raise ValueError('invalid_time_range')
        with self.store._conn() as c:
            rows = c.execute('SELECT data FROM user_events WHERE tenant_id=? AND user_id=? ORDER BY event_time,event_id', (tid, uid)).fetchall()
        events = [json.loads(r[0]) for r in rows]
        invalid = {e['metadata'].get('target_event_id') for e in events if e['event_type'] in ('undo', 'correction', 'unfavorite')}
        return [e for e in events if (not start or to_utc(e['event_time']) >= to_utc(start))
                and (not end or to_utc(e['event_time']) <= to_utc(end))
                and (not event_type or e['event_type'] == event_type)
                and (not active_only or (e['event_id'] not in invalid and e['event_type'] not in ('undo', 'correction', 'unfavorite')))]

    def record(self, event: UserEvent):
        self.owner(event.user_id, event.tenant_id)
        now = self.clock()
        at = to_utc(event.event_time) if event.event_time else now
        if at is None or at > now + timedelta(minutes=5):
            raise ValueError('invalid_event_time')
        data = event.model_dump()
        # Server-owned facts cannot be supplied by the caller.
        fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        data['event_time'] = to_utc_iso(at)
        with self.store._conn() as c:
            old = c.execute('SELECT data,fingerprint FROM user_events WHERE tenant_id=? AND user_id=? AND idempotency_key=?',
                            (event.tenant_id, event.user_id, event.idempotency_key)).fetchone()
            if old:
                if old['fingerprint'] != fingerprint:
                    raise ValueError('idempotency_key_conflict')
                return {'ok': True, 'duplicate': True, 'event': json.loads(old['data'])}
            if event.event_id and c.execute('SELECT 1 FROM user_events WHERE event_id=?', (event.event_id,)).fetchone():
                raise ValueError('event_id_conflict')
            for kind in ('session', 'run', 'task'):
                ref = data[kind + '_id']
                if not ref:
                    continue
                if kind == 'session':
                    if not c.execute('SELECT 1 FROM sessions WHERE session_id=? AND user_id=? AND tenant_id=?',
                                     (ref, event.user_id, event.tenant_id)).fetchone():
                        raise PermissionError('session_owner_mismatch')
                else:
                    obj = self.store.get_run(ref) if kind == 'run' else self.store.get_task(ref)
                    owner = (obj or {}) if kind == 'run' else (obj or {}).get('request', {})
                    if owner.get('user_id') != event.user_id or owner.get('tenant_id') != event.tenant_id:
                        raise PermissionError(kind + '_owner_mismatch')
            merchant = self.catalog.get_merchant(event.merchant_id) if event.merchant_id else None
            if event.merchant_id and not merchant:
                raise ValueError('merchant_not_found')
            product = next((p for p in merchant.products if p.product_id == event.product_id), None) if merchant else None
            if event.product_id and not product:
                raise ValueError('product_owner_mismatch')
            if event.task_id and event.merchant_id:
                task = self.store.get_task(event.task_id)
                if event.merchant_id not in {m['merchant_id'] for m in task.get('merchants', [])}:
                    raise ValueError('merchant_not_in_task')
            if event.event_type in ('undo', 'correction', 'unfavorite', 'repeat_purchase'):
                target = c.execute('SELECT data FROM user_events WHERE event_id=? AND tenant_id=? AND user_id=?',
                                   (event.metadata.get('target_event_id'), event.tenant_id, event.user_id)).fetchone()
                if not target:
                    raise PermissionError('target_event_not_found')
                target = json.loads(target[0])
                if target['event_type'] in ('undo', 'correction', 'unfavorite', 'repeat_purchase'):
                    raise ValueError('invalid_target_type')
                if event.event_type == 'unfavorite' and target['event_type'] != 'favorite':
                    raise ValueError('favorite_required')
                if event.event_type == 'repeat_purchase' and target['event_type'] not in ('order', 'consume'):
                    raise ValueError('purchase_required')
                if event.merchant_id and event.merchant_id != target['merchant_id']:
                    raise ValueError('target_merchant_mismatch')
                data['merchant_id'] = target['merchant_id']
            elif not merchant:
                raise ValueError('merchant_id_required')
            if event.event_type == 'consume':
                amount = event.metadata.get('amount')
                if (event.metadata.get('confirmed') is not True or not product
                        or isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 <= amount <= 100000):
                    raise ValueError('consumption_requires_product_amount_confirmation')
            if event.event_type == 'order' and event.metadata.get('confirmed') is not True:
                raise ValueError('manual_order_confirmation_required')
            if event.event_type == 'rating':
                rating = event.metadata.get('rating')
                if isinstance(rating, bool) or not isinstance(rating, (int, float)) or not 1 <= rating <= 5:
                    raise ValueError('rating_must_be_1_to_5')
            data.update(event_id=event.event_id or 'evt_' + uuid.uuid4().hex, received_at=to_utc_iso(now),
                        learnable=event.learn and self.settings.enable_behavior_learning and self.settings_for(event.user_id, event.tenant_id).learning_enabled,
                        facts={'category': merchant.category, 'tags': merchant.tags,
                               'merchant_name': merchant.name, 'product_name': product.name if product else None,
                               'price': product.price if product else merchant.avg_price} if merchant else {})
            c.execute('INSERT INTO user_events VALUES(?,?,?,?,?,?,?,?)',
                      (data['event_id'], event.tenant_id, event.user_id, event.idempotency_key,
                       data['event_time'], event.event_type, fingerprint, json.dumps(data, ensure_ascii=False)))
            self._project(event.user_id, event.tenant_id)
            from rec_agent.profile import ProfileService
            ProfileService(self).rebuild(event.user_id, event.tenant_id, now=now)
        return {'ok': True, 'duplicate': False, 'event': data}

    def _project(self, uid, tid):
        """Rebuild only ledger-owned legacy negative projection, including undo."""
        all_events = self.events(uid, tid)
        touched = {e['merchant_id'] for e in all_events if e['event_type'] in ('not_interested', 'dislike')}
        with self.store._conn() as c:
            for mid in touched:
                c.execute('DELETE FROM not_interested WHERE user_id=? AND merchant_id=?', (uid, mid))
            for e in self.events(uid, tid, active_only=True):
                if e['event_type'] in ('not_interested', 'dislike'):
                    self.store.upsert_not_interested(uid, e['merchant_id'], created_at=e['event_time'],
                        expires_at=to_utc_iso(to_utc(e['event_time']) + timedelta(days=self.settings.not_interested_ttl_days)))


def migrate(store):
    """Additive, repeatable v3 migration. Legacy tenant comes from its owning task."""
    with store._conn() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS user_events(event_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, event_time TEXT NOT NULL,
            event_type TEXT NOT NULL, fingerprint TEXT NOT NULL, data TEXT NOT NULL,
            UNIQUE(tenant_id,user_id,idempotency_key));
        CREATE INDEX IF NOT EXISTS idx_events_owner_time ON user_events(tenant_id,user_id,event_time,event_type);
        CREATE TABLE IF NOT EXISTS learned_preferences(tenant_id TEXT,user_id TEXT,preference_id TEXT,data TEXT,
            PRIMARY KEY(tenant_id,user_id,preference_id));
        CREATE TABLE IF NOT EXISTS preference_controls(tenant_id TEXT,user_id TEXT,preference_id TEXT,data TEXT,
            PRIMARY KEY(tenant_id,user_id,preference_id));
        CREATE TABLE IF NOT EXISTS learning_settings(tenant_id TEXT,user_id TEXT,data TEXT,
            PRIMARY KEY(tenant_id,user_id));
        ''')
        if c.execute('SELECT 1 FROM schema_migrations WHERE version=3').fetchone():
            return
        for row in c.execute('SELECT f.*,t.tenant_id,t.payload_json FROM feedback f JOIN tasks t ON f.task_id=t.task_id').fetchall():
            task = json.loads(row['payload_json'])
            if task.get('request', {}).get('user_id') != row['user_id']:
                continue
            if task.get('request', {}).get('tenant_id', 't_demo') != row['tenant_id']:
                continue
            event = dict(event_id='legacy_feedback_' + str(row['id']), tenant_id=row['tenant_id'], user_id=row['user_id'],
                event_type=row['event_type'], merchant_id=row['merchant_id'], product_id=None, session_id=None, run_id=None,
                task_id=row['task_id'], event_time=to_utc_iso(row['event_time']), received_at=to_utc_iso(row['event_time']),
                context={}, source='legacy', metadata={}, facts={}, learn=True, learnable=True,
                idempotency_key='legacy_feedback_' + str(row['id']))
            c.execute('INSERT OR IGNORE INTO user_events VALUES(?,?,?,?,?,?,?,?)',
                      (event['event_id'], row['tenant_id'], row['user_id'], event['idempotency_key'], event['event_time'],
                       event['event_type'], 'legacy', json.dumps(event, ensure_ascii=False)))
        c.execute('INSERT OR IGNORE INTO schema_migrations VALUES(3)')
