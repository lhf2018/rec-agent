"""Materialized profile, durable user corrections, and evidence-backed summaries."""
import json
from datetime import timedelta

from rec_agent.learning import learn, scope_at, preference_id
from rec_agent.timeutil import to_utc, to_utc_iso

DIMENSIONS = {'category': '品类', 'taste': '口味', 'merchant': '商家', 'price_range': '消费金额',
              'meal_time': '用餐时间', 'novelty': '尝鲜倾向'}


class ProfileService:
    def __init__(self, behavior):
        self.behavior, self.store = behavior, behavior.store

    def rebuild(self, uid, tid, now=None):
        self.behavior.owner(uid, tid)
        now = now or self.behavior.clock()
        with self.store._conn() as c:
            if not self.behavior.settings.enable_behavior_learning or not self.behavior.settings_for(uid, tid).learning_enabled:
                return self._stored(uid, tid)
            events = self.behavior.events(uid, tid, active_only=True)
            prefs = learn(events, uid, tid, now, self.behavior.settings)
            controls = {r['preference_id']: json.loads(r['data']) for r in c.execute(
                'SELECT * FROM preference_controls WHERE tenant_id=? AND user_id=?', (tid, uid))}
            for p in prefs:
                control = controls.get(p['preference_id']) or controls.get(preference_id(p['dimension'], p['value'], {}))
                if control:
                    p['status'] = control['status']
                    if control['status'] == 'confirmed':
                        p.update(source='confirmed', confidence=1.0, value=control.get('value') or p['value'], score=control.get('score', p['score']))
                if to_utc(p['expires_at']) <= now and p['source'] == 'inferred' and p['status'] not in ('deleted', 'rejected'):
                    p['status'] = 'expired'
            c.execute('DELETE FROM learned_preferences WHERE tenant_id=? AND user_id=?', (tid, uid))
            for p in prefs:
                c.execute('INSERT INTO learned_preferences VALUES(?,?,?,?)',
                          (tid, uid, p['preference_id'], json.dumps(p, ensure_ascii=False)))
        return sorted(prefs, key=lambda p: p['preference_id'])

    def _stored(self, uid, tid):
        with self.store._conn() as c:
            prefs = [json.loads(r[0]) for r in c.execute(
                'SELECT data FROM learned_preferences WHERE tenant_id=? AND user_id=? ORDER BY preference_id', (tid, uid))]
            controls = {r[0]: json.loads(r[1]) for r in c.execute(
                'SELECT preference_id,data FROM preference_controls WHERE tenant_id=? AND user_id=?', (tid, uid))}
            for p in prefs:
                control = controls.get(p['preference_id']) or controls.get(preference_id(p['dimension'], p['value'], {}))
                if control:
                    p['status'] = control['status']
                    if p['status'] == 'confirmed':
                        p.update(source='confirmed', confidence=1.0, score=control.get('score', p['score']), value=control.get('value') or p['value'])
            return prefs

    def get(self, uid, tid, now=None):
        now = now or self.behavior.clock()
        prefs = self.rebuild(uid, tid, now)
        visible = [p for p in prefs if p['status'] in ('active', 'confirmed', 'insufficient')]
        for p in visible:
            merchant = self.behavior.catalog.get_merchant(p['value']) if p['dimension'] == 'merchant' else None
            p['display_value'] = merchant.name if merchant else {'lunch': '午餐', 'dinner': '晚餐', 'other': '其他时段',
                'explore': '尝试不同商家', 'repeat': '重复消费'}.get(p['value'], p['value'])
        memories = self.store.list_memories(uid, tid, now=now)
        explicit = [m for m in memories if m['memory_type'] in ('preference', 'constraint')]
        seed = self.behavior.catalog.get_user(uid)
        seeds = {'categories': seed.long_term_categories, 'tastes': seed.preferred_tags, 'merchants': seed.frequent_merchants}
        strong = [p for p in visible if p['status'] in ('active', 'confirmed') and not p['context_scope'] and abs(p['score']) > 0]
        summary = '；'.join(self.describe(p) for p in strong[:5]) or '暂无足够的独立行为证据，暂不能判断长期偏好。'
        return {'preferences': visible, 'explicit_memories': explicit, 'seeded': seeds, 'summary': summary,
                'settings': self.behavior.settings_for(uid, tid).model_dump(),
                'unknown_dimensions': ['budget_sensitivity', 'cuisine_taxonomy'],
                'changes': self.changes(uid, tid, now), 'updated_at': to_utc_iso(now)}

    def describe(self, p):
        merchant = self.behavior.catalog.get_merchant(p['value']) if p['dimension'] == 'merchant' else None
        value = merchant.name if merchant else p['value']
        scope = p['context_scope']
        label = ({'weekday':'工作日','weekend':'周末'}.get(scope.get('day_type'), '') +
                 {'lunch':'午餐','dinner':'晚餐','other':'其他时段'}.get(scope.get('meal'), ''))
        direction = '倾向避免' if p['score'] < 0 else '倾向选择'
        return f"{p['first_observed_at'][:10]}至{p['last_observed_at'][:10]}，{p['evidence_count']}条独立证据支持{label}{DIMENSIONS.get(p['dimension'], p['dimension'])}「{value}」{direction}的判断（启发式可信度 {p['confidence']:.0%}）"

    def evidence(self, uid, tid, pid):
        self.behavior.owner(uid, tid)
        p = next((p for p in self.rebuild(uid, tid) if p['preference_id'] == pid), None)
        if not p:
            raise ValueError('preference_not_found')
        events = {e['event_id']: e for e in self.behavior.events(uid, tid, active_only=True)}
        return {'preference': p, 'explanation': self.describe(p),
                'events': [events[e] for e in p['evidence_refs'] if e in events],
                'confidence_note': '确定性启发式分数，不是经过校准的真实概率。'}

    def act(self, uid, tid, pid, action, value=None):
        with self.store._conn() as c:
            p = next((p for p in self.rebuild(uid, tid) if p['preference_id'] == pid), None)
            if not p:
                raise ValueError('preference_not_found')
            if action == 'relearn':
                c.execute('DELETE FROM preference_controls WHERE tenant_id=? AND user_id=? AND preference_id=?', (tid, uid, pid))
            else:
                status = {'confirm': 'confirmed', 'reject': 'rejected', 'delete': 'deleted', 'correct': 'confirmed'}[action]
                if action == 'correct' and not value:
                    raise ValueError('correction_value_required')
                if action == 'correct':
                    merchants = self.behavior.catalog.all_merchants()
                    domains = {'category': {m.category for m in merchants}, 'merchant': {m.merchant_id for m in merchants},
                               'taste': {t for m in merchants for t in m.tags}, 'price_range': {'0–25','25–35','35–50','50+'},
                               'meal_time': {'lunch','dinner','other'}, 'novelty': {'repeat','explore'}}
                    if value not in domains.get(p['dimension'], set()):
                        raise ValueError('unknown_preference_value')
                control = {'status': status, 'value': value, 'score': 1.0 if action == 'correct' else p['score'],
                           'updated_at': to_utc_iso(self.behavior.clock())}
                # A global correction also covers all existing context-specific versions.
                related = [q['preference_id'] for q in self.rebuild(uid, tid) if q['dimension'] == p['dimension']
                           and q['value'] == p['value'] and (not p['context_scope'] or q['preference_id'] == pid)]
                for related_id in related:
                    c.execute('INSERT INTO preference_controls VALUES(?,?,?,?) ON CONFLICT(tenant_id,user_id,preference_id) DO UPDATE SET data=excluded.data',
                              (tid, uid, related_id, json.dumps(control, ensure_ascii=False)))
            self.rebuild(uid, tid)
        return {'ok': True, 'action': action, 'preference_id': pid}

    def clear(self, uid, tid, raw=False):
        self.behavior.owner(uid, tid)
        with self.store._conn() as c:
            for p in self.rebuild(uid, tid):
                c.execute('INSERT OR REPLACE INTO preference_controls VALUES(?,?,?,?)',
                          (tid, uid, p['preference_id'], json.dumps({'status': 'deleted'})))
            if raw:
                events = self.behavior.events(uid, tid)
                for ref in {e['event_id'] for e in events} | {e['task_id'] for e in events if e.get('task_id')}:
                    c.execute("DELETE FROM memories WHERE tenant_id=? AND user_id=? AND source='feedback' AND evidence_ref=?", (tid, uid, ref))
                for e in events:
                    if e['event_type'] in ('not_interested', 'dislike'):
                        c.execute('DELETE FROM not_interested WHERE user_id=? AND merchant_id=?', (uid, e['merchant_id']))
                c.execute('DELETE FROM user_events WHERE tenant_id=? AND user_id=?', (tid, uid))
                # Old feedback rows contain copies of the same events.
                c.execute('DELETE FROM feedback WHERE user_id=? AND task_id IN (SELECT task_id FROM tasks WHERE tenant_id=?)', (uid, tid))
                c.execute('DELETE FROM exposures WHERE user_id=? AND task_id IN (SELECT task_id FROM tasks WHERE tenant_id=?)', (uid, tid))
            c.execute('DELETE FROM learned_preferences WHERE tenant_id=? AND user_id=?', (tid, uid))
        return {'ok': True, 'raw_events_deleted': raw, 'suppression_retained': True}

    def changes(self, uid, tid, now=None):
        now = now or self.behavior.clock()
        events = [e for e in self.behavior.events(uid, tid, active_only=True)
                  if e.get('learnable', True) and e['event_type'] in ('select', 'order', 'consume') and to_utc(e['event_time']) <= now]
        # Deduplicate conversion funnel using the same learner's independent decisions.
        from rec_agent.learning import decisions
        events = [e for e, _ in decisions(events, self.behavior.settings)]
        recent = [e for e in events if to_utc(e['event_time']) > now - timedelta(days=7)]
        prior = [e for e in events if now - timedelta(days=30) < to_utc(e['event_time']) <= now - timedelta(days=7)]
        if len(recent) < 3 or len(prior) < 3:
            return {'sufficient': False, 'items': [], 'message': '最近7天与此前23天暂无足够的独立选择证据。'}
        cats = sorted({e.get('facts', {}).get('category') for e in recent + prior} - {None})
        items = []
        for cat in cats:
            a = sum(e.get('facts', {}).get('category') == cat for e in recent)
            b = sum(e.get('facts', {}).get('category') == cat for e in prior)
            items.append({'category': cat, 'recent_count': a, 'recent_total': len(recent), 'prior_count': b,
                          'prior_total': len(prior), 'delta': round(a / len(recent) - b / len(prior), 4)})
        return {'sufficient': True, 'items': items, 'message': '比较最近7天与此前23天的独立选择占比。'}

    def consumption(self, uid, tid, start=None, end=None, category=None):
        events = self.behavior.events(uid, tid, start=start, end=end, event_type='consume', active_only=True)
        events = [e for e in events if not category or e.get('facts', {}).get('category') == category]
        # One consumption per decision chain.
        from rec_agent.learning import decisions
        events = [e for e, _ in decisions(events, self.behavior.settings, learnable_only=False)]
        amounts = [e['metadata']['amount'] for e in events if 'amount' in e['metadata']]
        lunches = [e['metadata']['amount'] for e in events if 'amount' in e['metadata'] and
                   scope_at(e['event_time'], self.behavior.settings.learning_utc_offset_minutes)['meal'] == 'lunch']
        return {'count': len(events), 'amount_count': len(amounts), 'total_amount': sum(amounts),
                'average_amount': sum(amounts) / len(amounts) if amounts else None,
                'lunch_count': len(lunches), 'lunch_average': sum(lunches) / len(lunches) if lunches else None,
                'event_refs': [e['event_id'] for e in events], 'start': start, 'end': end}
