"""Page-visit recommendations, isolated from chat and gated by proactive policy."""
import hashlib
import json
from datetime import timedelta, timezone

from pydantic import BaseModel, ConfigDict, Field

from rec_agent.models import CreateTaskRequest, Scene
from rec_agent.timeutil import to_utc_iso, utc_now
from rec_agent.weather import WeatherProvider


class VisitLocation(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)


class PageVisit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    tenant_id: str = 't_demo'
    user_id: str
    location: VisitLocation
    location_source: str = Field(default='demo', pattern='^(demo|manual|device)$')
    utc_offset_minutes: int = Field(default=480, ge=-720, le=840)
    weather_enabled: bool = True
    radius_m: int = Field(default=3000, ge=100, le=10000)


REASONS = {
    'not_authorized': '当前未开启个性化主动推荐。你仍然可以在右侧主动提问。',
    'personal_timing_paused': '主动推荐已暂停，按你的设置保持安静。',
    'dnd_window': '现在是免打扰时间，先不推送餐厅。想吃点什么，随时在对话里告诉我。',
    'personal_quiet_hours': '现在是你设置的免打扰时间，主动推荐暂不打扰。',
    'outside_personal_window': '还没到你希望接收推荐的时段。',
    'personal_frequency_cap': '已达到你设置的推荐次数，本轮不再增加推荐。',
    'freq_cap': '今天的主动推荐次数已达上限。',
    'personal_cooldown': '距离上次推荐还不久，稍后再给你新建议。',
    'cooldown': '距离上次推荐还不久，稍后再给你新建议。',
    'recent_conversion_suppress': '最近已经有消费记录，先不重复打扰。',
    'category_opt_out': '当前用户已关闭这类主动推荐。',
    'no_candidates': '附近暂无同时符合预算、忌口和距离的样例餐厅。',
    'pending': '这一场景正在生成推荐，稍后刷新查看。',
    'duplicate_scene_suppress': '这个场景最近已推荐过，暂不重复推送。',
    'similar_category_suppress': '最近已推荐相似品类，先不重复打扰。',
}


def period_at(hour):
    if 5 <= hour < 10:
        return 'breakfast', '早餐', '新的一天，从好好吃饭开始'
    if 10 <= hour < 14:
        return 'lunch', '午餐', '午餐时间，给自己一点好滋味'
    if 14 <= hour < 17:
        return 'afternoon', '午后', '忙碌的间隙，也照顾一下自己'
    if 17 <= hour < 21:
        return 'dinner', '晚餐', '今天辛苦了，晚餐吃点合心意的'
    return 'night', '夜间', '夜深了，把节奏慢下来'


def context_bonus(candidate, context):
    """A bounded soft adjustment, always after hard filtering and learned ranking."""
    weather = context.get('weather') or {}
    bonus, signals = 0, []
    if weather.get('available'):
        wet = weather['precipitation_mm'] > 0 or weather['weather_code'] in (51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99)
        if wet and candidate.distance_m <= 1000:
            bonus += 3
            signals.append('有降水，优先较近的选择')
        if weather['temperature_c'] <= 12 and candidate.category == '面食':
            bonus += 2
            signals.append('天气偏凉，面食作为暖餐选择')
        if weather['temperature_c'] >= 28 and ('清淡' in candidate.tags or candidate.category == '轻食'):
            bonus += 2
            signals.append('天气偏热，提供清爽选择')
    if context.get('meal_period') == 'breakfast' and candidate.category == '咖啡':
        bonus += 1
        signals.append('早餐时段的轻量选择')
    return bonus, signals


def apply_context(engine_out, context):
    for candidate in engine_out.candidates:
        bonus, signals = context_bonus(candidate, context)
        candidate.score_details.setdefault('base_score', candidate.score)
        candidate.score_details.setdefault('explanation_evidence_refs', [])
        candidate.score_details.setdefault('ranking_preference_ids', [])
        candidate.score += bonus
        candidate.score_details.update(scene_bonus=bonus, scene_signals=signals, final_score=candidate.score)
    engine_out.candidates.sort(key=lambda candidate: candidate.score, reverse=True)


class ProactiveService:
    def __init__(self, service, weather=None, clock=utc_now):
        self.service, self.weather, self.clock = service, weather or WeatherProvider(), clock

    def visit(self, request):
        service, now = self.service, self.clock()
        service.behavior.owner(request.user_id, request.tenant_id)
        snapshot = service.snapshots.build(request.user_id, now=now)
        snapshot.user_initiated = False
        # Explicit user timezone takes precedence over a browser-reported offset.
        offset = (snapshot.delivery_preferences['utc_offset_minutes']
                  if snapshot.delivery_preferences_explicit else request.utc_offset_minutes)
        local = now.astimezone(timezone(timedelta(minutes=offset)))
        period, period_label, title = period_at(local.hour)
        # Stable half-hour scene identity, independent of page reload and weather refresh.
        profile_signature = [snapshot.hard.model_dump(), sorted(snapshot.used_memory_ids),
                             snapshot.preferred_tags, snapshot.long_term_categories, snapshot.frequent_merchants,
                             snapshot.learned_personalization,
                             sorted((p['preference_id'], p['status'], p['value']) for p in snapshot.learned_preferences)]
        identity = [request.tenant_id, request.user_id, int(now.timestamp()) // 1800,
                    round(request.location.lng, 3), round(request.location.lat, 3), offset, request.radius_m,
                    request.weather_enabled, profile_signature]
        scene_id = 'visit_' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:28]
        scene = Scene(scene_id=scene_id, trigger='impression', channel='page_visit',
                      occurred_at=local.isoformat(), location=request.location.model_dump(),
                      radius_m=request.radius_m, meal_period=period)
        eligibility = service.policy.check_eligibility(snapshot, scene)
        weather = self.weather.current(request.location.lng, request.location.lat,
                                       enabled=request.weather_enabled and snapshot.allow_personalized, now=now)
        preferences = list(dict.fromkeys(snapshot.preferred_tags + snapshot.long_term_categories))[:4] if snapshot.allow_personalized else []
        base = {'generated_at': to_utc_iso(now), 'local_time': local.isoformat(), 'utc_offset_minutes': offset,
                'meal_period': period, 'meal_label': period_label, 'title': title,
                'location': {'source': request.location_source, 'lng': request.location.lng, 'lat': request.location.lat,
                             'radius_m': request.radius_m},
                'weather': weather, 'preferences': preferences,
                'constraints': {'dietary_forbid': snapshot.hard.dietary_forbid, 'budget_max': snapshot.hard.budget_max},
                'data_source': 'local_fixture_catalog', 'is_demo_data': True,
                'note': '商家、价格与营业状态为本地样例；天气来自独立天气服务。',
                'reused': False}
        if not eligibility.ok:
            return {**base, 'state': 'quiet', 'reason_code': eligibility.reason_code,
                    'message': REASONS.get(eligibility.reason_code, '当前场景暂不主动推荐。'),
                    'recommendation': None, 'cards': []}
        context = {'meal_period': period, 'weather': weather}

        def current_gate(merchants):
            latest = service.snapshots.build(request.user_id)
            decision = service.policy.check_eligibility(latest, scene)
            if not decision.ok:
                return decision.reason_code
            allowed = {c.merchant_id: c for c in service.engine.run(latest, scene).candidates}
            for merchant in merchants:
                candidate = allowed.get(merchant.merchant_id)
                if (candidate is None or not {p.product_id for p in merchant.products} <= {p.product_id for p in candidate.products}
                        or not service.guard.validate_memory_refs(merchant.memory_ids, latest)):
                    return 'constraints_changed'
            return None

        key = f'{request.tenant_id}:{request.user_id}:impression:{scene_id}'
        existing = service.store.get_by_idempotency(key)
        if existing and existing.get('merchants'):
            from rec_agent.models import RecommendedMerchant
            merchants = [RecommendedMerchant.model_validate(m) for m in existing['merchants']]
            rejection = current_gate(merchants)
            if rejection:
                return {**base, 'state': 'quiet', 'reason_code': rejection,
                        'message': REASONS.get(rejection, '偏好或约束已变化，本轮不再展示旧推荐。'),
                        'recommendation': None, 'cards': []}
            result = existing
            base['reused'] = True
            cached_run = service.store.get_run(existing['task_id']) or {}
            used_weather = cached_run.get('phase_data', {}).get('scene_context', {}).get('weather')
            if used_weather is not None:
                base['weather'] = {**used_weather, 'cached': True}
        else:
            result = service.create_task(CreateTaskRequest(user_id=request.user_id, tenant_id=request.tenant_id, scene=scene),
                context={'proactive': True, 'page_visit': True, 'scene_context': context,
                         'delivery_gate': current_gate}).model_dump(mode='json')
        cards = []
        for merchant in result.get('merchants', []):
            raw = service.catalog.get_merchant(merchant['merchant_id'])
            if raw is None:
                continue
            from rec_agent.engine import _haversine_m
            distance = round(_haversine_m(request.location.lng, request.location.lat, raw.lng, raw.lat))
            signals = list(merchant.get('score_details', {}).get('scene_signals', []))
            if raw.merchant_id in snapshot.frequent_merchants:
                signals.append('来自你常选的商家')
            elif set(raw.tags) & set(preferences) or raw.category in preferences:
                signals.append('符合你记录的口味')
            if snapshot.hard.budget_max is not None:
                signals.append(f'符合 {snapshot.hard.budget_max:g} 元预算上限')
            cards.append({**merchant, 'category': raw.category, 'avg_price': raw.avg_price,
                          'distance_m': distance, 'signals': signals or ['按距离和现有偏好筛选'],
                          'products': [{**p, 'price': next((item.price for item in raw.products if item.product_id == p['product_id']), None)}
                                       for p in merchant.get('products', [])]})
        reason = result.get('fallback_reason') or result.get('decision_reason_code') or result['status']
        return {**base, 'state': 'ready' if cards else ('loading' if result['status'] in ('pending', 'running') else 'quiet'),
                'reason_code': reason, 'message': '根据此刻的场景，为你挑了这些。' if cards else REASONS.get(reason, '本轮没有新的主动推荐。'),
                'recommendation': {key: value for key, value in result.items() if key in ('task_id', 'status', 'merchants', 'source', 'metrics')},
                'cards': cards}
