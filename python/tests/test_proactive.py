import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.memory import MemoryPolicy
from rec_agent.proactive import PageVisit, ProactiveService, period_at
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import to_utc, to_utc_iso, utc_now
from rec_agent.weather import WeatherProvider, weather_label

UID = 'u_noodle_regular'
NOON = utc_now().replace(hour=4, minute=10, second=0, microsecond=0)


class Weather:
    def __init__(self, **extra):
        self.extra = extra
        self.calls = []

    def current(self, lng, lat, *, enabled=True, now=None):
        self.calls.append((lng, lat, enabled))
        return ({'available': True, 'temperature_c': 8, 'precipitation_mm': 1.2,
                 'weather_code': 61, 'label': '降雨', 'observed_at': to_utc_iso(NOON),
                 'source': 'test_weather', **self.extra} if enabled else
                {'available': False, 'reason': 'disabled', 'label': '未启用天气'})


@pytest.fixture
def service(tmp_path):
    return RecommendationService(Catalog(), Store(tmp_path/'proactive.db'),
                                 Settings(use_mock_llm=True, enable_llm=True, similar_suppress_minutes=0))


def request(**overrides):
    return PageVisit(user_id=overrides.pop('user_id', UID), location={'lng':121.47, 'lat':31.23}, **overrides)


def visit(service, at=NOON, weather=None, **kwargs):
    return ProactiveService(service, weather or Weather(), clock=lambda: at).visit(request(**kwargs))


def timing(service, **values):
    return MemoryPolicy(service.store).propose(UID, 't_demo', {
        'memory_type': 'instruction', 'source': 'user_explicit',
        'content': {'key':'delivery_preferences', 'value':json.dumps({'utc_offset_minutes':480, **values})},
        'evidence_ref':'test-timing'}, trusted=True)


def test_page_visit_generates_guarded_recommendations_with_no_model_or_chat_messages(service):
    class NoModel:
        def complete(self, *args, **kwargs):
            raise AssertionError('A page visit must not trigger a paid model call')
    service.settings.use_mock_llm = False
    service.loop.llm = NoModel()
    result = visit(service)
    assert result['state'] == 'ready' and result['cards']
    assert result['recommendation']['metrics']['model_calls'] == 0
    assert result['meal_label'] == '午餐' and result['local_time'][11:16] == '12:10'
    assert result['is_demo_data'] and result['weather']['source'] == 'test_weather'
    assert any(card['score_details']['scene_bonus'] > 0 for card in result['cards'])
    assert any('天气偏凉' in ' '.join(card['signals']) for card in result['cards'])
    assert any('天气偏凉' in card['reason'] for card in result['cards'])
    with service.store._conn() as c:
        assert c.execute('SELECT COUNT(*) FROM messages').fetchone()[0] == 0
        assert c.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0
    run = service.store.get_run(result['recommendation']['task_id'])
    assert run['phase_data']['scene_context']['weather']['temperature_c'] == 8


def test_refresh_same_time_slot_is_idempotent_across_instances_and_restart(service):
    first, second = visit(service), visit(service, at=NOON+timedelta(minutes=1))
    assert second['reused']
    assert first['recommendation']['task_id'] == second['recommendation']['task_id']
    new_service = RecommendationService(Catalog(), Store(service.store.path), service.settings)
    assert visit(new_service)['recommendation']['task_id'] == first['recommendation']['task_id']
    assert service.store.count_deliveries_since(UID, NOON-timedelta(days=1)) == 1


def test_concurrent_page_visits_share_claim(service):
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: visit(service), range(2)))
    ids = {row['recommendation']['task_id'] for row in rows if row['recommendation']}
    assert len(ids) == 1
    assert service.store.count_deliveries_since(UID, NOON-timedelta(days=1)) == 1


@pytest.mark.parametrize('values,at,reason', [
    ({}, NOON.replace(hour=16), 'dnd_window'),
    ({'enabled':False}, NOON, 'personal_timing_paused'),
    ({'quiet_hours':[[11,14]]}, NOON, 'personal_quiet_hours'),
    ({'preferred_hours':[[17,20]]}, NOON, 'outside_personal_window'),
])
def test_visit_respects_dnd_and_user_timing(service, values, at, reason):
    if values:
        timing(service, **values)
    result = visit(service, at=at)
    assert result['state'] == 'quiet' and result['reason_code'] == reason
    assert not result['cards'] and result['recommendation'] is None


def test_disabled_personalization_never_restores_it_or_sends_weather(service):
    weather = Weather()
    result = visit(service, weather=weather, user_id='u_opt_out')
    assert result['reason_code'] == 'not_authorized' and not result['cards']
    assert result['preferences'] == [] and not weather.calls[0][2]


def test_frequency_cap_and_new_permission_changes_hide_old_results(service):
    timing(service, max_per_day=1)
    assert visit(service)['cards']
    blocked = visit(service)
    assert blocked['reason_code'] == 'personal_frequency_cap' and blocked['cards'] == []
    timing(service, enabled=False)
    assert visit(service)['reason_code'] == 'personal_timing_paused'


def test_weather_failure_is_explicit_and_does_not_block_recommendations(service):
    class Offline:
        def current(self, *args, **kwargs):
            return {'available':False, 'label':'天气暂不可用', 'reason':'unavailable'}
    result = visit(service, weather=Offline())
    assert result['cards'] and not result['weather']['available']
    assert all(card['score_details']['scene_bonus'] == 0 for card in result['cards'])
    assert all('天气' not in ' '.join(card['signals']) for card in result['cards'])


def test_budget_allergy_and_location_apply_to_page_cards(service):
    MemoryPolicy(service.store).propose(UID, 't_demo', {'memory_type':'constraint', 'source':'user_explicit',
        'content':{'key':'dietary_forbid', 'value':['蛋','辣']}, 'evidence_ref':'test'}, trusted=True)
    service.catalog.get_user(UID).hard.budget_max = 40
    result = visit(service)
    assert result['cards']
    for card in result['cards']:
        assert card['avg_price'] <= 40 and card['distance_m'] <= 3000
        merchant = service.catalog.get_merchant(card['merchant_id'])
        assert not set(merchant.tags).intersection({'蛋','辣'})
        for item in card['products']:
            product = next(p for p in merchant.products if p.product_id == item['product_id'])
            assert not set(product.dietary_tags).intersection({'蛋','辣'})
    far = request()
    far.location.lng = 0
    far.location.lat = 0
    response = ProactiveService(service, Weather(), clock=lambda:NOON).visit(far)
    assert response['cards'] == [] and response['reason_code'] == 'no_candidates'


def test_changed_constraints_never_replay_old_meal_and_owners_are_separate(service):
    first = visit(service)
    service.catalog.get_user(UID).hard.blocked_merchants = [first['cards'][0]['merchant_id']]
    second = visit(service)
    assert first['recommendation']['task_id'] != second['recommendation']['task_id']
    assert first['cards'][0]['merchant_id'] not in {c['merchant_id'] for c in second['cards']}
    another = visit(service, user_id='u_dietary')
    assert another['recommendation']['task_id'] != first['recommendation']['task_id']
    assert 'm_blocked_demo' not in {c['merchant_id'] for c in another['cards']}


def test_weather_cache_replay_shows_evidence_used_for_ranking(service):
    first = visit(service, weather=Weather(temperature_c=8))
    second = visit(service, weather=Weather(temperature_c=35))
    assert second['reused'] and second['weather']['temperature_c'] == first['weather']['temperature_c']
    assert second['weather']['cached']


def test_recommendation_task_can_be_explained_in_a_new_chat_without_a_new_delivery(service):
    from rec_agent.conversation import ConversationService
    from rec_agent.models import MessageRequest
    result = visit(service)
    tid = result['recommendation']['task_id']
    count = service.store.count_deliveries_since(UID, NOON-timedelta(days=1))
    explained = ConversationService(service).message('from-proactive', MessageRequest(
        tenant_id='t_demo', user_id=UID, message='为什么推荐清汤面馆？', task_id=tid))
    assert explained['state']=='completed' and explained['recommendation'] is None
    assert '清汤面馆' in explained['reply'] and '天气偏凉' in explained['reply']
    assert service.store.count_deliveries_since(UID, NOON-timedelta(days=1)) == count
    other = MessageRequest(tenant_id='t_demo', user_id='u_newcomer', message='为什么推荐？', task_id=tid)
    with pytest.raises(PermissionError):
        ConversationService(service).message('not-the-owner', other)


def test_explicit_timezone_precedes_browser_timezone_and_boundaries(service):
    timing(service, utc_offset_minutes=480)
    result = visit(service, utc_offset_minutes=-480)
    assert result['utc_offset_minutes'] == 480 and result['local_time'][11:16] == '12:10'
    assert period_at(6)[0]=='breakfast' and period_at(12)[0]=='lunch'
    assert period_at(15)[0]=='afternoon' and period_at(18)[0]=='dinner' and period_at(23)[0]=='night'


@pytest.mark.parametrize('changes', [
    {'location':{'lng':181,'lat':31}}, {'location':{'lng':float('nan'),'lat':31}},
    {'location_source':'invented'}, {'weather_enabled':'yes'}, {'utc_offset_minutes':10000},
    {'radius_m':100000}, {'force':True}, {'occurred_at':'2026-12-24T12:00:00+08:00'},
])
def test_request_never_accepts_fake_clock_policy_bypass_or_invalid_location(changes):
    values = {'user_id':UID, 'location':{'lng':121.47,'lat':31.23}, **changes}
    with pytest.raises(ValidationError):
        PageVisit.model_validate(values)


def test_http_owner_validation_and_tool_mcp_metadata(service):
    import rec_agent.api as api
    with patch.object(api,'service',service), patch('rec_agent.proactive.WeatherProvider',return_value=Weather()), TestClient(api.app) as client:
        body = request().model_dump()
        body['tenant_id']='another'
        assert client.post('/v1/proactive/visit',json=body).status_code == 404
        info=client.get('/v1/assistant-tools').json()
        assert info['mcp']['available'] and not info['mcp']['external_connection_verified']
        assert info['mcp']['transport']=='stdio' and len(info['tools'])==4


def test_weather_provider_bounds_coordinates_caches_and_hides_failures():
    import rec_agent.weather as weather
    weather._cache.clear()
    class Response:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,*args): return json.dumps({'current':{'time':to_utc_iso(NOON),'temperature_2m':10,
            'precipitation':0,'weather_code':2,'is_day':1}}).encode()
    with patch.object(weather,'urlopen',return_value=Response()) as fetch:
        first=WeatherProvider().current(121.47312,31.23456,now=NOON)
        assert first['available'] and first['label']=='多云'
        assert 'latitude=31.23' in fetch.call_args.args[0].full_url
        assert '121.47312' not in fetch.call_args.args[0].full_url
        assert WeatherProvider().current(121.47312,31.23456,now=NOON)['cached']
        assert fetch.call_count==1
        assert WeatherProvider().current(0,0,enabled=False)['reason']=='disabled'
    weather._cache.clear()
    with patch.object(weather,'urlopen',side_effect=OSError('secret must never leak')):
        result=WeatherProvider().current(121,31,now=NOON)
        assert not result['available'] and 'secret' not in json.dumps(result)
    weather._cache.clear()
    with patch.object(weather,'urlopen',return_value=Response()):
        assert not WeatherProvider().current(121,31,now=NOON+timedelta(days=1))['available']
    assert weather_label(61)=='降雨' and weather_label(75)=='降雪'
