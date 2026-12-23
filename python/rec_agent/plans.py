"""Persistent lunch goals, bounded occurrences and an in-process scheduler.

The database is the queue. Leases fence workers; recommendation delivery and its
terminal result commit together. Ambiguous interrupted work is never replayed.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rec_agent.models import CreateTaskRequest, Location, Scene
from rec_agent.timeutil import to_utc, to_utc_iso, utc_now

log = logging.getLogger(__name__)
TERMINAL = {'delivered', 'skipped', 'missed', 'needs_review', 'cancelled'}


class LunchPlanRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: str = Field(min_length=1, max_length=100)
    days: int = Field(default=5, ge=1, le=30)
    budget_max: float = Field(default=30, gt=0, le=10000, allow_inf_nan=False)
    local_time: str = '11:30'
    utc_offset_minutes: int = Field(default=480, ge=-720, le=840)
    start_date: date | None = None
    avoid_repeat_category: bool = True
    location: Location

    @field_validator('local_time')
    @classmethod
    def valid_time(cls, value):
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
            raise ValueError('time_must_be_HH_MM')
        return value

    @field_validator('location')
    @classmethod
    def valid_location(cls, value):
        import math
        if not (math.isfinite(value.lng) and math.isfinite(value.lat)
                and -180 <= value.lng <= 180 and -90 <= value.lat <= 90):
            raise ValueError('invalid_location')
        return value


class PlanAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['pause', 'resume', 'cancel']


def migrate(store):
    with store._conn() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS personal_plans (
            plan_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
            request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
            data TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(tenant_id,user_id,request_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS plan_occurrences (
            occurrence_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, due_at TEXT NOT NULL,
            expires_at TEXT NOT NULL, state TEXT NOT NULL, lease_until TEXT,
            token TEXT, result TEXT, reason TEXT, updated_at TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_plan_due ON plan_occurrences(state,due_at)')
        c.execute('''CREATE TABLE IF NOT EXISTS plan_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_plan_events ON plan_events(plan_id,id)')


class PlanService:
    def __init__(self, service, clock=utc_now):
        self.service, self.store, self.clock = service, service.store, clock

    def _event(self, pid, kind, **data):
        with self.store._conn() as c:
            c.execute('INSERT INTO plan_events(plan_id,occurred_at,kind,data) VALUES(?,?,?,?)',
                      (pid, to_utc_iso(self.clock()), kind, json.dumps(data)))

    def create(self, uid, tid, body: LunchPlanRequest):
        self.service.behavior.owner(uid, tid)
        now = self.clock()
        zone = timezone(timedelta(minutes=body.utc_offset_minutes))
        local = now.astimezone(zone)
        first = body.start_date or local.date()
        fingerprint = body.model_dump_json()
        with self.store._conn() as c:
            old = c.execute('SELECT plan_id,fingerprint FROM personal_plans WHERE tenant_id=? AND user_id=? AND request_id=?',
                            (tid, uid, body.request_id)).fetchone()
            if old:
                if old['fingerprint'] != fingerprint:
                    raise ValueError('request_id_conflict')
                return self.get(uid, tid, old['plan_id'])
            if first < local.date() or first > local.date() + timedelta(days=366):
                raise ValueError('start_date_out_of_range')
            pid = 'plan_' + uuid.uuid4().hex
            data = body.model_dump(mode='json')
            data['completion_criteria'] = ['all_weekday_slots_terminal', 'recommendations_guarded', 'consumption_explicit_only']
            c.execute('INSERT INTO personal_plans VALUES(?,?,?,?,?,?,?,?)',
                      (pid, tid, uid, body.request_id, fingerprint, 'active', json.dumps(data), to_utc_iso(now)))
            count, day = 0, first
            while count < body.days:
                due = datetime.combine(day, time.fromisoformat(body.local_time), zone)
                # Today is eligible only while its scheduled time has not passed.
                if day.weekday() < 5 and due >= now:
                    oid = pid + ':' + day.isoformat()
                    c.execute('INSERT INTO plan_occurrences VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (oid, pid, to_utc_iso(due), to_utc_iso(due + timedelta(minutes=60)),
                               'pending', None, None, None, None, to_utc_iso(now)))
                    count += 1
                day += timedelta(days=1)
            self._event(pid, 'created', days=body.days, budget_max=body.budget_max)
        return self.get(uid, tid, pid)

    def get(self, uid, tid, pid):
        self.service.behavior.owner(uid, tid)
        with self.store._conn() as c:
            row = c.execute('SELECT * FROM personal_plans WHERE plan_id=? AND tenant_id=? AND user_id=?', (pid, tid, uid)).fetchone()
            if not row:
                raise PermissionError('plan_not_found')
            plan = dict(row)
            slots = [dict(r) for r in c.execute('SELECT * FROM plan_occurrences WHERE plan_id=? ORDER BY due_at', (pid,))]
            plan['events'] = [{**dict(r), 'data': json.loads(r['data'])} for r in c.execute('SELECT occurred_at,kind,data FROM plan_events WHERE plan_id=? ORDER BY id', (pid,))]
        plan['data'] = json.loads(plan['data'])
        plan.pop('fingerprint')
        for slot in slots:
            slot['result'] = json.loads(slot['result']) if slot['result'] else None
            slot.pop('token')
            slot.pop('lease_until')
        plan['occurrences'] = slots
        plan['progress'] = {'total': len(slots), 'finished': sum(s['state'] in TERMINAL for s in slots),
                            'delivered': sum(s['state'] == 'delivered' for s in slots)}
        # Only confirmed, non-retracted events linked to this plan's recommendations count.
        task_ids = {s['result']['task_id'] for s in slots if s['result']}
        from rec_agent.learning import decisions
        events = [e for e in self.service.behavior.events(uid, tid, event_type='consume', active_only=True)
                  if e.get('task_id') in task_ids]
        consumed = [e for e, _ in decisions(events, self.service.settings, learnable_only=False)]
        plan['summary'] = {'confirmed_consumptions': len(consumed),
                           'confirmed_amount': round(sum(e['metadata']['amount'] for e in consumed), 2),
                           'over_budget_count': sum(e['metadata']['amount'] > plan['data']['budget_max'] for e in consumed),
                           'evidence_event_ids': [e['event_id'] for e in consumed],
                           'unknown_slots': sum(s['state'] == 'delivered' and not any(
                               e['task_id'] == s['result']['task_id'] for e in consumed) for s in slots)}
        return plan

    def list(self, uid, tid):
        self.service.behavior.owner(uid, tid)
        with self.store._conn() as c:
            ids = [r[0] for r in c.execute('SELECT plan_id FROM personal_plans WHERE tenant_id=? AND user_id=? ORDER BY created_at DESC', (tid, uid))]
        return [self.get(uid, tid, pid) for pid in ids]

    def act(self, uid, tid, pid, action):
        with self.store._conn() as c:
            plan = self.get(uid, tid, pid)
            target = {'pause': 'paused', 'resume': 'active', 'cancel': 'cancelled'}[action]
            if plan['status'] == target:
                return plan
            if plan['status'] in ('completed', 'cancelled'):
                raise ValueError('plan_already_terminal')
            for slot in plan['occurrences']:
                if slot['state'] != 'running':
                    continue
                key = f"{tid}:{uid}:time_slot:{slot['occurrence_id']}"
                cached = self.store.get_by_idempotency(key)
                if cached and cached['status'] not in ('pending', 'running'):
                    c.execute('UPDATE plan_occurrences SET state=?,result=?,reason=?,token=NULL,lease_until=NULL WHERE occurrence_id=?',
                              (self._result_state(cached), json.dumps(cached), 'reconciled', slot['occurrence_id']))
            c.execute('UPDATE personal_plans SET status=? WHERE plan_id=?', (target, pid))
            # Revoke in-flight workers. A committed delivery remains visible as history.
            c.execute("UPDATE plan_occurrences SET state=?,token=NULL,lease_until=NULL,updated_at=? WHERE plan_id=? AND state IN ('pending','running')",
                      ('cancelled' if action == 'cancel' else 'pending', to_utc_iso(self.clock()), pid))
            if action != 'cancel' and not c.execute("SELECT 1 FROM plan_occurrences WHERE plan_id=? AND state IN ('pending','running')", (pid,)).fetchone():
                c.execute("UPDATE personal_plans SET status='completed' WHERE plan_id=?", (pid,))
            self._event(pid, action)
        return self.get(uid, tid, pid)

    def tick(self):
        """Claim one slot at a time; do not hold a write transaction over model I/O."""
        now = self.clock()
        with self.store._conn() as c:
            rows = c.execute("""SELECT o.occurrence_id FROM plan_occurrences o JOIN personal_plans p USING(plan_id)
                WHERE p.status='active' AND o.due_at<=? AND
                (o.state='pending' OR (o.state='running' AND o.lease_until<=?)) ORDER BY o.due_at LIMIT 50""",
                             (to_utc_iso(now), to_utc_iso(now))).fetchall()
        for row in rows:
            try:
                self._execute(row[0])
            except Exception:
                # No raw provider exception or user data in scheduler logs.
                log.error('personal plan occurrence failed; recovery will reconcile its lease')

    def _execute(self, oid):
        now = self.clock()
        token = uuid.uuid4().hex
        with self.store._conn() as c:
            row = c.execute('SELECT * FROM plan_occurrences WHERE occurrence_id=?', (oid,)).fetchone()
            if not row or row['state'] in TERMINAL:
                return
            if row['state'] == 'running' and to_utc(row['lease_until']) > now:
                return
            p = c.execute('SELECT * FROM personal_plans WHERE plan_id=?', (row['plan_id'],)).fetchone()
            if p['status'] != 'active' or to_utc(row['due_at']) > now:
                return
            # Earlier slots of the same plan must settle before category context is read.
            if c.execute("SELECT 1 FROM plan_occurrences WHERE plan_id=? AND due_at<? AND state IN ('pending','running')",
                         (p['plan_id'], row['due_at'])).fetchone():
                return
            c.execute("UPDATE plan_occurrences SET state='running',token=?,lease_until=?,updated_at=? WHERE occurrence_id=?",
                      (token, to_utc_iso(now + timedelta(seconds=max(300, self.service.settings.task_timeout_ms / 1000 + 120))), to_utc_iso(now), oid))
            self._event(p['plan_id'], 'claimed', occurrence_id=oid, recovered=row['state'] == 'running')
        plan = self.get(p['user_id'], p['tenant_id'], p['plan_id'])
        key = f"{p['tenant_id']}:{p['user_id']}:time_slot:{oid}"
        cached = self.store.get_by_idempotency(key)
        if cached:
            state = 'needs_review' if cached['status'] in ('pending', 'running') else self._result_state(cached)
            self._finish(oid, token, state, cached, 'interrupted_recommendation' if state == 'needs_review' else 'reconciled')
            return
        if now >= to_utc(row['expires_at']):
            self._finish(oid, token, 'missed', None, 'delivery_window_expired')
            return
        cfg = plan['data']
        previous = next((s for s in reversed(plan['occurrences']) if s['due_at'] < row['due_at'] and s['state'] == 'delivered'), None)
        excluded = set()
        if previous and cfg['avoid_repeat_category']:
            categories = {self.service.catalog.get_merchant(m['merchant_id']).category for m in previous['result']['merchants']}
            excluded = {m.merchant_id for m in self.service.catalog.merchants.values() if m.category in categories}
        zone = timezone(timedelta(minutes=cfg['utc_offset_minutes']))
        scene = Scene(scene_id=oid, trigger='time_slot', occurred_at=now.astimezone(zone).isoformat(),
                      location=cfg['location'], meal_period='lunch')

        def delivery_gate(merchants):
            # Called inside the same transaction as result and delivery persistence.
            with self.store._conn() as c:
                live = c.execute('SELECT o.token,p.status FROM plan_occurrences o JOIN personal_plans p USING(plan_id) WHERE occurrence_id=?', (oid,)).fetchone()
                if not live or live['token'] != token or live['status'] != 'active':
                    return 'plan_paused_or_cancelled'
            if self.clock() >= to_utc(row['expires_at']):
                return 'delivery_window_expired'
            fresh = self.service.snapshots.build(p['user_id'], now=self.clock())
            current_scene = scene.model_copy(update={'occurred_at': self.clock().astimezone(zone).isoformat()})
            eligibility = self.service.policy.check_eligibility(fresh, current_scene)
            if not eligibility.ok:
                return eligibility.reason_code
            delivery = self.service.policy.check_delivery(fresh, [m.merchant_id for m in merchants])
            if not delivery.ok:
                return delivery.reason_code
            # New hard constraints added while the model was working also apply.
            maximum = min(cfg['budget_max'], fresh.hard.budget_max if fresh.hard.budget_max is not None else float('inf'))
            for item in merchants:
                merchant = self.service.catalog.get_merchant(item.merchant_id)
                if (not merchant or merchant.status != 'online' or not merchant.is_open
                        or merchant.category in fresh.category_opt_out
                        or merchant.avg_price > maximum
                        or (fresh.hard.budget_min is not None and merchant.avg_price < fresh.hard.budget_min)
                        or set(merchant.tags) & set(fresh.hard.dietary_forbid)):
                    return 'plan_constraints_changed'
                for product in item.products:
                    fact = next((p for p in merchant.products if p.product_id == product.product_id), None)
                    if not fact or not fact.in_stock or fact.price > maximum or set(fact.dietary_tags) & set(fresh.hard.dietary_forbid):
                        return 'plan_constraints_changed'
            return None

        # Separate executor per occurrence: mutable tool state cannot leak into chat.
        from rec_agent.service import RecommendationService
        worker = RecommendationService(self.service.catalog, self.store, self.service.settings)
        result = worker.create_task(CreateTaskRequest(tenant_id=p['tenant_id'], user_id=p['user_id'], scene=scene),
            context={'proactive': True, 'message': '午餐预算计划', 'intent': '', 'budget_max': cfg['budget_max'],
                     'excluded_merchants': sorted(excluded), 'delivery_gate': delivery_gate,
                     'plan_context': {'plan_id': p['plan_id'], 'occurrence_id': oid, 'budget_max': cfg['budget_max'],
                         'previous_task_id': previous['result']['task_id'] if previous else None,
                         'excluded_merchant_ids': sorted(excluded)}})
        data = result.model_dump(mode='json')
        self._finish(oid, token, self._result_state(data), data, data.get('fallback_reason') or data.get('decision_reason_code'))

    @staticmethod
    def _result_state(result):
        if result['status'] in ('pending', 'running', 'failed'):
            return 'needs_review'
        return 'delivered' if result.get('merchants') and result['status'] in ('succeeded', 'degraded') else 'skipped'

    def _finish(self, oid, token, state, result, reason):
        with self.store._conn() as c:
            changed = c.execute('UPDATE plan_occurrences SET state=?,result=?,reason=?,token=NULL,lease_until=NULL,updated_at=? WHERE occurrence_id=? AND token=?',
                      (state, json.dumps(result) if result else None, reason, to_utc_iso(self.clock()), oid, token)).rowcount
            if not changed:
                return
            pid = c.execute('SELECT plan_id FROM plan_occurrences WHERE occurrence_id=?', (oid,)).fetchone()[0]
            self._event(pid, 'occurrence_finished', occurrence_id=oid, state=state, reason=reason,
                        task_id=result.get('task_id') if result else None)
            if not c.execute("SELECT 1 FROM plan_occurrences WHERE plan_id=? AND state IN ('pending','running')", (pid,)).fetchone():
                c.execute("UPDATE personal_plans SET status='completed' WHERE plan_id=? AND status='active'", (pid,))

    def handle_message(self, sid, req, mid):
        """Narrow supported grammar; ambiguous instructions never create schedules."""
        text = req.message.strip()
        is_plan = '午餐' in text and ('计划' in text or
            ('工作日' in text and any(w in text for w in ('未来', '接下来'))))
        if not is_plan:
            return None
        with self.store._conn() as c:
            session = self.store.get_session(sid, req.user_id, req.tenant_id)
            task_id = req.task_id or session.get('task_id')
            if task_id:
                owner = (self.service.get_task(task_id) or {}).get('request', {})
                if owner.get('user_id') != req.user_id or owner.get('tenant_id') != req.tenant_id:
                    raise PermissionError('task_owner_mismatch')
            old = c.execute('SELECT session_id,content,response FROM messages WHERE message_id=?', (mid,)).fetchone()
            if old:
                if old['session_id'] != sid or old['content'] != req.message:
                    raise ValueError('message_id_conflict')
                return json.loads(old['response'])
            plan = None
            control = re.fullmatch(r'(?:请|帮我)?(暂停|取消|恢复)(?:我的)?午餐计划[。！!\s]*', text)
            action = {'暂停': 'pause', '取消': 'cancel', '恢复': 'resume'}[control[1]] if control else None
            if action:
                plans = [p for p in self.list(req.user_id, req.tenant_id) if p['status'] in ('active', 'paused')]
                if len(plans) == 1:
                    plan = self.act(req.user_id, req.tenant_id, plans[0]['plan_id'], action)
                    answer = {'pause': '午餐计划已暂停。', 'cancel': '午餐计划已取消。', 'resume': '午餐计划已恢复；过期时段不会补发。'}[action]
                else:
                    answer = '请打开顶部「午餐计划」，选择要操作的计划。'
            else:
                days = re.search(r'(\d+|[一二三四五六七八九十两]+)个?工作日', text)
                budget = re.search(r'(\d+(?:\.\d+)?)\s*元', text)
                at = re.search(r'(?<!\d)((?:[01]?\d|2[0-3])[:：][0-5]\d)', text)
                # A bounded grammar prevents quietly ignoring conditions or negation.
                supported = re.fullmatch(r'(?:未来|接下来)(\d+|[一二三四五六七八九十两]+)个?工作日[，,、\s]*午餐(?:每次)?(?:不超过|控制在|预算)?\d+(?:\.\d+)?元(?:以内)?[，,、\s]*(?:每天)?(?:[01]?\d|2[0-3])[:：][0-5]\d(?:给我建议|推荐|提醒我)?(?:[，,、\s]*(?:不要连续两天同品类|不要连续推荐同一种))?[。！!\s]*', text)
                if supported and days and budget and at and req.scene:
                    word = days[1]
                    count = int(word) if word.isdigit() else {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}.get(word)
                    if count and 1 <= count <= 30 and 0 < float(budget[1]) <= 10000:
                        hour, minute = at[1].replace('：', ':').split(':')
                        plan = self.create(req.user_id, req.tenant_id, LunchPlanRequest(request_id=mid, days=count,
                            budget_max=float(budget[1]), local_time=f'{int(hour):02}:{minute}', location=req.scene.location,
                            avoid_repeat_category='不要连续' in text))
                if plan:
                    answer = f"已创建 {plan['data']['days']} 个工作日的午餐计划，每次不超过 {plan['data']['budget_max']:g} 元，UTC+08:00 {plan['data']['local_time']} 检查推荐。可在顶部查看、暂停或取消；服务运行时执行，过期时段不补发。"
                else:
                    answer = '请在顶部「午餐计划」填写条件，或说“未来5个工作日，午餐每次不超过30元，11:30给我建议，不要连续两天同品类”。自然语言计划按 UTC+08:00 执行，其他时区请用计划表单设置。'
            self.store.save_session(sid, req.user_id, req.tenant_id, self.store.get_session(sid, req.user_id, req.tenant_id))
            rid = 'run_' + uuid.uuid4().hex
            self.store.create_run(rid, req.tenant_id, req.user_id, 'plan_management', text, self.clock() + timedelta(seconds=30), sid)
            for state in ('context_ready', 'validating', 'completed'):
                self.service.runtime.transition(rid, state, 'plan_management')
            payload = {'session_id': sid, 'message_id': mid, 'run_id': rid, 'state': 'completed', 'reply': answer,
                       'recommendation': None, 'plan': plan}
            self.store.save_message(mid, sid, 'user', req.message, payload)
            self.store.save_message('reply_' + mid, sid, 'assistant', answer)
            return payload
