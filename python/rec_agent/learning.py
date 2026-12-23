"""Pure deterministic preference learner. Confidence is a heuristic, not probability."""
import hashlib
import json
import math
from collections import defaultdict
from datetime import timedelta

from rec_agent.timeutil import to_utc, to_utc_iso

VERSION = 'deterministic-v3.1'


def preference_id(dimension, value, scope):
    return 'pref_' + hashlib.sha256(json.dumps([dimension, value, scope], sort_keys=True,
                                              ensure_ascii=False).encode()).hexdigest()[:24]


def scope_at(at, offset=480):
    local = to_utc(at) + timedelta(minutes=offset)
    return {'day_type': 'weekend' if local.weekday() >= 5 else 'weekday',
            'meal': 'lunch' if 10 <= local.hour < 15 else ('dinner' if 17 <= local.hour < 22 else 'other')}


def price_band(amount):
    return '0–25' if amount <= 25 else ('25–35' if amount <= 35 else ('35–50' if amount <= 50 else '50+'))


def features(event, offset=480):
    facts = event.get('facts', {})
    pairs = [('merchant', event['merchant_id'])] if event.get('merchant_id') else []
    if facts.get('category'):
        pairs.append(('category', facts['category']))
    pairs.extend(('taste', t) for t in facts.get('tags', []) if t != facts.get('category'))
    # Actual spending and time habits require a confirmed consumption, never impressions or clicks.
    if event['event_type'] == 'consume':
        amount = event['metadata'].get('amount')
        if isinstance(amount, (int, float)):
            pairs.append(('price_range', price_band(amount)))
        pairs.append(('meal_time', scope_at(event['event_time'], offset)['meal']))
    return pairs


def decisions(events, settings, learnable_only=True):
    """One strongest signal per merchant / decision; cap repeated clicks per local day."""
    groups = defaultdict(list)
    strong_days = {(e.get('merchant_id'), (to_utc(e['event_time']) + timedelta(minutes=settings.learning_utc_offset_minutes)).date())
                   for e in events if abs(settings.behavior_weights.get(e['event_type'], 0)) >= .5 and e.get('learnable', True)}
    for e in events:
        if (learnable_only and not e.get('learnable', True)) or e['event_type'] in ('repeat_purchase', 'undo', 'correction', 'unfavorite'):
            continue
        local = to_utc(e['event_time']) + timedelta(minutes=settings.learning_utc_offset_minutes)
        if e['event_type'] == 'click' and (e.get('merchant_id'), local.date()) in strong_days:
            continue
        chain = e.get('task_id') or e.get('metadata', {}).get('decision_id') or (
            local.date().isoformat() + ':' + scope_at(e['event_time'], settings.learning_utc_offset_minutes)['meal'])
        # Repeated clicks, even with invented decision ids, yield at most one evidence per day/merchant.
        if e['event_type'] == 'click':
            chain = 'click:' + local.date().isoformat()
        groups[(e.get('merchant_id'), str(chain))].append(e)
    out = []
    for group in groups.values():
        weighted = []
        for e in group:
            w = settings.behavior_weights.get(e['event_type'], 0)
            if e['event_type'] == 'rating':
                w = (e['metadata']['rating'] - 3) * .75
            weighted.append((e, w))
        # Keep conflicting signs as evidence, but never add each step of a conversion funnel.
        for sign in (-1, 1):
            same = [(e, w) for e, w in weighted if w * sign > 0]
            if same:
                out.append(max(same, key=lambda p: (abs(p[1]), p[0]['event_time'], p[0]['event_id'])))
    return sorted(out, key=lambda p: (p[0]['event_time'], p[0]['event_id']))


def confidence(weights, times, now, half_life, parameters=None):
    from rec_agent.config import Settings
    params = {**Settings.model_fields['confidence_parameters'].default, **(parameters or {})}
    strength = sum(abs(w) for w in weights)
    consistency = abs(sum(weights)) / strength if strength else 0
    strong = sum(abs(w) >= params['strong_threshold'] for w in weights)
    span = max(0, (max(times) - min(times)).total_seconds() / 86400) if times else 0
    recency = math.exp(-math.log(2) * max(0, (now - max(times)).total_seconds() / 86400) / half_life) if times else 0
    floor = params['span_floor']
    result = (1 - math.exp(-strength / params['strength_scale'])) * consistency * min(1, strong / params['independent_target']) * (floor + (1-floor) * min(1, span / params['span_days'])) * recency
    return round(min(params['cap'], result), 6)


def learn(events, uid, tid, now, settings):
    groups = defaultdict(list)
    decision_list = decisions([e for e in events if to_utc(e['event_time']) <= now], settings)
    for event, weight in decision_list:
        scope = scope_at(event['event_time'], settings.learning_utc_offset_minutes)
        for dimension, value in features(event, settings.learning_utc_offset_minutes):
            for context in ({}, scope):
                groups[(dimension, value, json.dumps(context, sort_keys=True))].append((event, weight))
    # Novelty / repetition only from distinct confirmed consumption decisions.
    consumed = [e for e, _ in decision_list if e['event_type'] == 'consume']
    seen = set()
    for e in consumed:
        repeated = e['merchant_id'] in seen
        seen.add(e['merchant_id'])
        if len(seen) + int(repeated) > 1:
            groups[('novelty', 'repeat' if repeated else 'explore', '{}')].append((e, 1.0))
    result = []
    for (dimension, value, encoded_scope), evidence in sorted(groups.items()):
        half = settings.preference_half_lives.get(dimension, settings.preference_half_life_days)
        weights = [w * math.exp(-math.log(2) * max(0, (now - to_utc(e['event_time'])).total_seconds() / 86400) / half)
                   if settings.enable_preference_decay else w for e, w in evidence]
        times = [to_utc(e['event_time']) for e, _ in evidence]
        conf = confidence(weights, times, now, half if settings.enable_preference_decay else 1e9, settings.confidence_parameters)
        scope = json.loads(encoded_scope)
        result.append(dict(preference_id=preference_id(dimension, value, scope), user_id=uid, tenant_id=tid,
            dimension=dimension, value=value, score=round(math.tanh(sum(weights) / settings.preference_strength_scale), 9), confidence=conf,
            source='inferred', evidence_count=len(evidence), evidence_refs=[e['event_id'] for e, _ in evidence],
            context_scope=scope, first_observed_at=to_utc_iso(min(times)), last_observed_at=to_utc_iso(max(times)),
            updated_at=to_utc_iso(now), expires_at=to_utc_iso(max(times) + timedelta(days=half * settings.preference_expiry_half_lives)),
            status='active' if conf >= settings.preference_min_confidence else 'insufficient', algorithm_version=VERSION))
    return result
