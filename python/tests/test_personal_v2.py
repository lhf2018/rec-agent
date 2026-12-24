import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.llm import LLMResponse, ToolCall, LLMError
from rec_agent.models import CreateTaskRequest, MessageRequest, Scene
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import utc_now, to_utc_iso
from rec_agent.understanding import interpret

UID = 'u_newcomer'
SCENE = {'scene_id': 'v2', 'trigger': 'refresh', 'occurred_at': '2026-12-22T04:00:00Z',
         'location': {'lng': 121.47, 'lat': 31.23}}


@pytest.fixture
def svc(tmp_path):
    return RecommendationService(Catalog(), Store(tmp_path/'v2.db'), Settings(use_mock_llm=True))


def say(svc, message, sid='v2', **kwargs):
    return ConversationService(svc).message(sid, MessageRequest(
        tenant_id='t_demo', user_id=UID, message=message, scene=SCENE, **kwargs))


@pytest.mark.parametrize('text,key,temporary', [
    ('今天不吃辣', 'dietary_forbid', True), ('以后别推辣的', 'dietary_forbid', False),
    ('今天不想吃辣', 'dietary_forbid', True), ('我对花生过敏', 'dietary_forbid', False),
    ('以后喜欢清淡', 'preferred_tags', False), ('今天想吃清淡的', 'preferred_tags', True),
])
def test_language_scope(text, key, temporary):
    parsed = interpret(text)
    if temporary:
        assert not parsed['proposals']
    else:
        assert parsed['proposals'][0]['content']['key'] == key


@pytest.mark.parametrize('text', ['不是不吃辣，只是今天胃不舒服', '如果下雨才推荐面食', '并非不喜欢清淡'])
def test_ambiguous_never_persists(text, svc):
    result = say(svc, text)
    assert result['state'] == 'awaiting_user'
    assert not svc.store.list_memories(UID)


@pytest.mark.parametrize('text,cap', [('30元以内', 30), ('预算20元', 20), ('不超过25元', 25)])
def test_budget_is_enforced(svc, text, cap):
    rec = say(svc, text)['recommendation']
    for m in rec['merchants']:
        merchant = svc.catalog.get_merchant(m['merchant_id'])
        assert merchant.avg_price <= cap
        assert all(p.price <= cap for p in merchant.products if p.product_id in {x['product_id'] for x in m['products']})


def test_temporary_forbid_expires_without_long_term_write(svc):
    result = say(svc, '今天不吃辣')
    assert result['short_term']['temporary_forbid'] == ['辣']
    assert not svc.store.list_memories(UID)
    for m in result['recommendation']['merchants']:
        assert '辣' not in svc.catalog.get_merchant(m['merchant_id']).tags
    data = svc.store.get_session('v2', UID, 't_demo')
    data['intent_expires_at'] = to_utc_iso(utc_now()-timedelta(seconds=1))
    svc.store.save_session('v2', UID, 't_demo', data)
    subsequent = say(svc, '想吃面食')
    assert 'temporary_forbid' not in subsequent['short_term']


def test_ordinal_binding_and_ambiguous_reference(svc):
    first = say(svc, '今天想吃清淡的')['recommendation']
    assert len(first['merchants']) >= 2
    target = first['merchants'][1]['merchant_id']
    second = say(svc, '第二家以前吃过，不喜欢')
    memory = svc.store.list_memories(UID, memory_type='constraint')[0]
    assert memory['content']['value'] == [target]
    assert memory['expires_at']
    assert target not in {m['merchant_id'] for m in second['recommendation']['merchants']}
    say(svc, '今天想吃清淡的', sid='ambiguous')
    assert say(svc, '别推刚才那家', sid='ambiguous')['state'] == 'awaiting_user'


def test_live_loop_observes_memory_then_finishes(svc):
    class Scripted:
        calls = 0
        def complete(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(tool_calls=[ToolCall('read', 'search_memory', {'keyword': '清淡'})], raw={'usage': {'total_tokens': 10}})
            assert messages[-1]['role'] == 'tool'
            assert json.loads(messages[-1]['content'])['ok']
            return LLMResponse(tool_calls=[ToolCall('done', 'finish_response', {'intent': 'explain'})], raw={'usage': {'total_tokens': 5}})
    svc.settings.use_mock_llm = False
    client = Scripted()
    svc.loop.llm = client
    result = say(svc, '为什么推荐这家')
    assert result['state'] == 'completed'
    assert result['metrics']['model_calls'] == 2
    assert result['metrics']['total_tokens'] == 15
    assert any(e['kind'] == 'tool_observation' for e in svc.store.run_events(result['run_id']))


def test_loop_rejection_observation_and_step_bound(svc):
    class Unbounded:
        def complete(self, messages, **kwargs):
            if len(messages) > 2:
                assert json.loads(messages[-1]['content'])['ok'] is False
            return LLMResponse(tool_calls=[ToolCall('bad', 'unknown_tool', {})])
    svc.settings.use_mock_llm = False
    svc.loop.llm = Unbounded()
    result = say(svc, '为什么推荐这家')
    assert result['state'] == 'degraded'
    assert result['metrics']['model_calls'] == svc.settings.react_max_steps


def test_loop_stops_on_ask_and_model_failure(svc):
    class Ask:
        def complete(self, *args, **kwargs):
            return LLMResponse(tool_calls=[ToolCall('ask', 'ask_user', {'question': '你的预算是多少元？'})])
    svc.settings.use_mock_llm = False
    svc.loop.llm = Ask()
    result = say(svc, '想吃点好吃的')
    assert result['state'] == 'awaiting_user'
    assert result['metrics']['model_calls'] == 1
    class Fail:
        def complete(self, *args, **kwargs):
            raise LLMError('model_down')
    svc.loop.llm = Fail()
    result = say(svc, '为什么推荐这家', sid='fail')
    assert result['state'] == 'degraded'


def test_api_history_timing_and_ownership(svc, monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api, 'service', svc)
    client = TestClient(api.app)
    say(svc, '今天清淡')
    assert client.get('/').status_code == 200
    assert client.get('/legacy').status_code == 404
    assert client.get('/static/index.html').status_code == 404
    assert 'href="/legacy"' not in client.get('/').text
    assert client.get('/static/personal.js').status_code == 200
    sessions = client.get(f'/v1/users/{UID}/sessions').json()['sessions']
    assert sessions[0]['session_id'] == 'v2'
    assert len(client.get('/v1/sessions/v2/messages', params={'user_id': UID}).json()['messages']) == 2
    assert client.get('/v1/sessions/v2/messages', params={'user_id': 'u_budget'}).status_code == 404
    body = {'enabled': True, 'max_per_day': 2, 'quiet_hours': [[9,18]], 'preferred_hours': [[11,12]]}
    assert client.put(f'/v1/users/{UID}/delivery-preferences', json=body).status_code == 200
    assert client.get('/v1/users/u_budget/delivery-preferences').json()['preferences']['quiet_hours'] == []
    assert client.put(f'/v1/users/{UID}/delivery-preferences', json={'quiet_hours': [[25,26]]}).status_code == 422


@pytest.mark.parametrize('message,when,reason', [
    ('工作时不要打扰', '2026-12-22T04:00:00Z', 'personal_quiet_hours'),
    ('午饭前推荐', '2026-12-22T06:00:00Z', 'outside_personal_window'),
])
def test_timing_natural_language_changes_policy(svc, message, when, reason):
    correction = say(svc, message)
    assert correction['state'] == 'completed'
    snap = svc.snapshots.build(UID)
    decision = svc.policy.check_eligibility(snap, Scene.model_validate({**SCENE, 'occurred_at': when}))
    assert decision.reason_code == reason
    snap.user_initiated = True
    assert svc.policy.check_eligibility(snap, Scene.model_validate(SCENE)).ok


def test_daily_cap_merge_and_no_auth_restore(svc):
    say(svc, '每天最多两次')
    say(svc, '工作时不要打扰')
    snap = svc.snapshots.build(UID)
    assert snap.delivery_preferences['max_per_day'] == 2
    assert snap.delivery_preferences['quiet_hours'] == [[9,18]]
    snap.runtime.delivery_count_in_window = 2
    assert svc.policy.check_eligibility(snap, Scene.model_validate({**SCENE,'occurred_at':'2026-12-22T12:00:00Z'})).reason_code == 'personal_frequency_cap'
    user = svc.catalog.get_user(UID)
    user.allow_personalized = False
    assert svc.policy.check_eligibility(svc.snapshots.build(UID), Scene.model_validate(SCENE)).reason_code == 'not_authorized'


def test_overnight_timing_offset_and_disabled(svc, monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api, 'service', svc)
    client = TestClient(api.app)
    url = f'/v1/users/{UID}/delivery-preferences'
    client.put(url, json={'quiet_hours':[[22,7]], 'utc_offset_minutes':480})
    snap = svc.snapshots.build(UID)
    scene = Scene.model_validate({**SCENE,'occurred_at':'2026-12-22T15:00:00Z'})
    assert svc.policy.check_eligibility(snap, scene).reason_code == 'personal_quiet_hours'
    client.put(url, json={'enabled':False})
    assert svc.policy.check_eligibility(svc.snapshots.build(UID), scene).reason_code == 'personal_timing_paused'


def test_mixed_scope_keeps_temporary_out_of_memory(svc):
    result = say(svc, '今天不吃辣，以后不吃蛋')
    assert result['short_term']['temporary_forbid'] == ['辣']
    assert svc.store.list_memories(UID)[0]['content']['value'] == ['蛋']


def test_negative_allergy_never_creates_constraint(svc):
    result = say(svc, '我对花生不过敏')
    assert result['state'] == 'awaiting_user'
    assert not svc.store.list_memories(UID)


def test_current_topic_and_long_term_constraint_are_separate(svc):
    say(svc, '今天想吃清淡的，以后别推辣的')
    memories = svc.store.list_memories(UID)
    assert len(memories) == 1
    assert memories[0]['memory_type'] == 'constraint'


def test_model_cannot_promote_temporary_need_into_permanent_correction(svc):
    class Misclassified:
        def complete(self, *args, **kwargs):
            return LLMResponse(tool_calls=[ToolCall('finish', 'finish_response', {'intent':'correct'})])
    svc.settings.use_mock_llm = False
    svc.settings.enable_llm = False
    svc.loop.llm = Misclassified()
    result = say(svc, '今天不吃辣，30元以内')
    assert result['state'] == 'completed'
    assert result['recommendation']['merchants']
    assert result['short_term']['budget_max'] == 30
    assert result['short_term']['temporary_forbid'] == ['辣']
    assert not svc.store.list_memories(UID)
