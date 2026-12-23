"""Virtual-clock lifecycle, delivery policy, crash windows and concurrent workers."""
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rec_agent.behavior import UserEvent
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.memory import MemoryPolicy
from rec_agent.models import MessageRequest
from rec_agent.plans import LunchPlanRequest, PlanService
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import to_utc, to_utc_iso

UID, TID = 'u_newcomer', 't_demo'
LOCATION = {'lng': 121.47, 'lat': 31.23}


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = [to_utc('2026-12-25T03:00:00Z')]  # Friday 11:00 Shanghai
    for name in ('service', 'engine', 'runtime.guard', 'runtime.budget'):
        module = importlib.import_module('rec_agent.' + name)
        monkeypatch.setattr(module, 'utc_now', lambda: clock[0])
    svc = RecommendationService(Catalog(), Store(tmp_path/'plans.db'),
        Settings(use_mock_llm=True, force_route='RULE_ENGINE', enable_plan_scheduler=False))
    svc.behavior.clock = lambda: clock[0]
    return svc, PlanService(svc, lambda: clock[0]), clock


def create(env, **kwargs):
    return env[1].create(UID, TID, LunchPlanRequest(request_id=kwargs.pop('request_id', 'first'), location=LOCATION, **kwargs))


def due(env, plan, i=0):
    env[2][0] = to_utc(plan['occurrences'][i]['due_at'])
    env[1].tick()
    return env[1].get(UID, TID, plan['plan_id'])


def delivery_count(svc):
    with svc.store._conn() as c:
        return c.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0]


def test_weekday_schedule_and_timezones(env):
    p = create(env)
    assert [s['due_at'] for s in p['occurrences']] == [
        f'2026-12-{d}T03:30:00Z' for d in ('25', '28', '29', '30', '31')]
    utc = create(env, request_id='utc', utc_offset_minutes=0)
    assert utc['occurrences'][0]['due_at'] == '2026-12-25T11:30:00Z'
    env[2][0] += timedelta(hours=1)
    after = create(env, request_id='after')
    assert after['occurrences'][0]['due_at'].startswith('2026-12-28')


def test_creation_idempotence_survives_clock_and_restart(env):
    p = create(env, start_date='2026-12-25')
    env[2][0] += timedelta(days=4)
    assert create(env, start_date='2026-12-25')['plan_id'] == p['plan_id']
    with pytest.raises(ValueError, match='conflict'):
        create(env, budget_max=20)
    restarted = RecommendationService(env[0].catalog, Store(env[0].store.path), env[0].settings)
    assert PlanService(restarted).get(UID, TID, p['plan_id'])['progress']['total'] == 5


@pytest.mark.parametrize('changes', [dict(days=0), dict(days=31), dict(local_time='24:00'),
    dict(local_time='9:30'), dict(budget_max=float('nan')), dict(budget_max=0),
    dict(location={'lng': 181, 'lat': 0}), dict(utc_offset_minutes=900)])
def test_invalid_plan_rejected(changes):
    with pytest.raises(ValidationError):
        LunchPlanRequest(**{'request_id': 'bad', 'location': LOCATION, **changes})


def test_no_early_delivery_then_once_and_budget_guard(env):
    p = create(env, days=1)
    env[1].tick()
    assert delivery_count(env[0]) == 0
    p = due(env, p)
    assert p['status'] == 'completed'
    slot = p['occurrences'][0]
    assert slot['state'] == 'delivered'
    for m in slot['result']['merchants']:
        merchant = env[0].catalog.get_merchant(m['merchant_id'])
        assert merchant.avg_price <= 30
        assert all(next(x for x in merchant.products if x.product_id == product['product_id']).price <= 30
                   for product in m['products'])
    assert env[0].get_trace(slot['result']['task_id'])['trace_summary']['guard_results']
    for _ in range(3):
        env[1].tick()
    assert delivery_count(env[0]) == 1
    assert p['summary']['confirmed_consumptions'] == 0 and p['summary']['unknown_slots'] == 1


def test_repeat_categories_and_five_day_completion(env):
    p = create(env)
    previous = set()
    for i in range(5):
        p = due(env, p, i)
        slot = p['occurrences'][i]
        if slot['state'] == 'delivered':
            categories = {env[0].catalog.get_merchant(m['merchant_id']).category for m in slot['result']['merchants']}
            assert not (categories & previous)
            previous = categories
    assert p['status'] == 'completed' and p['progress']['finished'] == 5


@pytest.mark.parametrize('restriction,reason', [
    ('opt_out', 'not_authorized'), ('dnd', 'dnd_window'), ('cap', 'freq_cap'),
    ('quiet', 'personal_quiet_hours'), ('paused', 'personal_timing_paused')])
def test_scheduled_runs_never_bypass_proactive_policy(env, restriction, reason):
    svc = env[0]
    if restriction == 'opt_out':
        svc.catalog.users[UID].allow_personalized = False
    if restriction == 'dnd':
        svc.settings.dnd_start_hour, svc.settings.dnd_end_hour = 10, 14
    if restriction == 'cap':
        svc.settings.freq_cap_per_day = 0
    if restriction in ('quiet', 'paused'):
        value = {'quiet_hours': [[10, 14]]} if restriction == 'quiet' else {'enabled': False}
        result = MemoryPolicy(svc.store).propose(UID, TID, dict(memory_type='instruction',
            content={'key': 'delivery_preferences', 'value': json.dumps(value)}, source='user_explicit'), trusted=True)
        assert result['ok']
    p = due(env, create(env, days=1))
    assert p['occurrences'][0]['state'] == 'skipped'
    assert p['occurrences'][0]['reason'] == reason
    assert delivery_count(svc) == 0


def test_pause_resume_expiry_and_cancel_terminal(env):
    p = create(env, days=2)
    env[1].act(UID, TID, p['plan_id'], 'pause')
    due(env, p)
    assert delivery_count(env[0]) == 0
    env[2][0] += timedelta(hours=2)
    env[1].act(UID, TID, p['plan_id'], 'resume')
    env[1].tick()
    p = env[1].get(UID, TID, p['plan_id'])
    assert p['occurrences'][0]['state'] == 'missed'
    p = env[1].act(UID, TID, p['plan_id'], 'cancel')
    assert p['occurrences'][1]['state'] == 'cancelled'
    due(env, p, 1)
    assert delivery_count(env[0]) == 0
    with pytest.raises(ValueError, match='terminal'):
        env[1].act(UID, TID, p['plan_id'], 'resume')


def test_concurrent_workers_claim_once(env):
    p = create(env, days=1)
    env[2][0] = to_utc(p['occurrences'][0]['due_at'])
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: PlanService(env[0], lambda: env[2][0]).tick(), range(4)))
    assert delivery_count(env[0]) == 1


def test_crash_after_recommendation_commit_reconciles_without_redelivery(env, monkeypatch):
    p = create(env, days=1)
    def crash(*args):
        raise RuntimeError('simulated_crash')
    original = env[1]._finish
    monkeypatch.setattr(env[1], '_finish', crash)
    due(env, p)
    assert delivery_count(env[0]) == 1
    monkeypatch.setattr(env[1], '_finish', original)
    env[2][0] += timedelta(minutes=6)
    env[1].tick()
    p = env[1].get(UID, TID, p['plan_id'])
    assert p['occurrences'][0]['state'] == 'delivered'
    assert delivery_count(env[0]) == 1


def test_crash_in_delivery_transaction_rolls_back_and_is_not_replayed(env, monkeypatch):
    p = create(env, days=1)
    original = env[0].store.save_task
    def crash(*args, **kwargs):
        if args[4] in ('succeeded', 'degraded'):
            raise RuntimeError('simulated_commit_failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(env[0].store, 'save_task', crash)
    due(env, p)
    assert delivery_count(env[0]) == 0
    monkeypatch.setattr(env[0].store, 'save_task', original)
    env[2][0] += timedelta(minutes=6)
    env[1].tick()
    p = env[1].get(UID, TID, p['plan_id'])
    assert p['occurrences'][0]['state'] == 'needs_review'
    assert delivery_count(env[0]) == 0


def test_crash_before_recommendation_claim_can_resume(env):
    p = create(env, days=1)
    slot = p['occurrences'][0]
    with env[0].store._conn() as c:
        c.execute("UPDATE plan_occurrences SET state='running',token='dead',lease_until=? WHERE occurrence_id=?",
                  (slot['due_at'], slot['occurrence_id']))
    p = due(env, p)
    assert p['occurrences'][0]['state'] == 'delivered'
    assert delivery_count(env[0]) == 1


@pytest.mark.parametrize('action', ['pause', 'cancel'])
def test_action_during_model_execution_blocks_delivery(env, monkeypatch, action):
    p = create(env, days=1)
    original = RecommendationService._rule_engine_result
    def interrupt(svc, baseline):
        result = original(svc, baseline)
        env[1].act(UID, TID, p['plan_id'], action)
        return result
    monkeypatch.setattr(RecommendationService, '_rule_engine_result', interrupt)
    p = due(env, p)
    assert p['status'] == ('paused' if action == 'pause' else 'cancelled')
    assert delivery_count(env[0]) == 0


def test_consumption_evidence_dedup_and_undo(env):
    p = due(env, create(env, days=1))
    slot = p['occurrences'][0]
    m = slot['result']['merchants'][0]
    event = UserEvent(user_id=UID, event_type='consume', task_id=slot['result']['task_id'],
        merchant_id=m['merchant_id'], product_id=m['products'][0]['product_id'],
        metadata={'confirmed': True, 'amount': 28}, idempotency_key='consume')
    saved = env[0].behavior.record(event)['event']
    env[0].behavior.record(event.model_copy(update={'idempotency_key': 'second-confirmation'}))
    summary = env[1].get(UID, TID, p['plan_id'])['summary']
    assert summary['confirmed_consumptions'] == 1 and summary['confirmed_amount'] == 28
    assert summary['unknown_slots'] == 0
    for e in env[0].behavior.events(UID, TID, event_type='consume'):
        env[0].behavior.record(UserEvent(user_id=UID, event_type='undo', metadata={'target_event_id': e['event_id']}, idempotency_key='undo:'+e['event_id']))
    assert env[1].get(UID, TID, p['plan_id'])['summary']['unknown_slots'] == 1


def test_natural_language_plan_and_message_replay(env):
    req = MessageRequest(user_id=UID, tenant_id=TID, message_id='natural',
        message='未来5个工作日，午餐每次不超过30元，11:30给我建议，不要连续两天同品类',
        scene={'scene_id': 'chat', 'trigger': 'refresh', 'occurred_at': to_utc_iso(env[2][0]), 'location': LOCATION})
    # Conversation uses the real creation clock; lifecycle behavior uses the virtual clock elsewhere.
    first = ConversationService(env[0]).message('chat', req)
    second = ConversationService(env[0]).message('chat', req)
    assert first == second and first['plan']['data']['days'] == 5
    assert first['plan']['data']['avoid_repeat_category'] is True
    assert len(env[1].list(UID, TID)) == 1
    response = ConversationService(env[0]).message('chat', req.model_copy(update={'message_id': 'pause', 'message': '暂停午餐计划'}))
    assert response['plan']['status'] == 'paused'


@pytest.mark.parametrize('text', ['不要暂停午餐计划', '未来5个工作日午餐不要创建计划',
    '未来5个工作日，午餐30元，11:30推荐，但只有下雨才提醒',
    '未来5个工作日，午餐30元，11:30推荐，预算40元'])
def test_ambiguous_or_negated_plan_never_creates_or_controls(env, text):
    p = create(env)
    response = ConversationService(env[0]).message('chat', MessageRequest(user_id=UID, tenant_id=TID,
        message=text, message_id='ambiguous'))
    assert response['plan'] is None
    assert env[1].get(UID, TID, p['plan_id'])['status'] == 'active'
    assert len(env[1].list(UID, TID)) == 1


def test_api_owner_checks_and_idempotence(env, monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api, 'service', env[0])
    with TestClient(api.app) as client:
        body = dict(request_id='api', location=LOCATION)
        p = client.post(f'/v1/users/{UID}/plans', json=body)
        assert p.status_code == 200
        pid = p.json()['plan_id']
        assert client.post(f'/v1/users/{UID}/plans', json=body).json()['plan_id'] == pid
        assert client.get(f'/v1/users/u_budget/plans/{pid}').status_code == 404
        assert client.post(f'/v1/users/u_budget/plans/{pid}/actions', json={'action': 'cancel'}).status_code == 404
        assert client.get(f'/v1/users/{UID}/plans/{pid}?tenant_id=other').status_code == 404
        assert client.post(f'/v1/users/{UID}/plans/{pid}/actions', json={'action': 'pause'}).json()['status'] == 'paused'
        assert client.post(f'/v1/users/{UID}/plans', json={**body, 'local_time': '25:00'}).status_code == 422


def test_scheduled_react_with_real_http_fake_provider(env):
    from rec_agent.testing.fake_llm import FakeLLMServer
    fake = FakeLLMServer()
    fake.start()
    try:
        settings = env[0].settings
        settings.use_mock_llm = False
        settings.force_route = 'REACT'
        settings.llm_api_key = 'local-fake-key'
        settings.llm_base_url = fake.base_url
        settings.llm_model = 'fake-model'
        p = due(env, create(env, days=1))
        slot = p['occurrences'][0]
        assert slot['state'] == 'delivered'
        assert slot['result']['source'] == 'agent'
        assert slot['result']['metrics']['model_calls'] > 0
        trace = env[0].get_trace(slot['result']['task_id'])
        assert trace['run']['phase_data']['plan_context']['plan_id'] == p['plan_id']
        assert 'personal_plan' in trace['run']['phase_data']['context_sources']
        assert [e['kind'] for e in p['events']] == ['created', 'claimed', 'occurrence_finished']
    finally:
        fake.stop()


def test_new_hard_budget_during_execution_blocks_delivery(env, monkeypatch):
    p = create(env, days=1)
    original = RecommendationService._rule_engine_result
    def change_constraint(svc, baseline):
        result = original(svc, baseline)
        svc.catalog.users[UID].hard.budget_max = 1
        return result
    monkeypatch.setattr(RecommendationService, '_rule_engine_result', change_constraint)
    p = due(env, p)
    assert p['occurrences'][0]['state'] == 'skipped'
    assert p['occurrences'][0]['reason'] == 'plan_constraints_changed'
    assert delivery_count(env[0]) == 0


def test_pause_after_delivery_commit_preserves_result(env, monkeypatch):
    p = create(env, days=1)
    original = env[1]._finish
    def crash(*args):
        raise RuntimeError('after_commit')
    monkeypatch.setattr(env[1], '_finish', crash)
    due(env, p)
    monkeypatch.setattr(env[1], '_finish', original)
    p = env[1].act(UID, TID, p['plan_id'], 'pause')
    assert p['status'] == 'completed'
    assert p['occurrences'][0]['state'] == 'delivered'
    assert delivery_count(env[0]) == 1


def test_repeated_resume_does_not_revoke_inflight_worker(env):
    p = create(env)
    oid = p['occurrences'][0]['occurrence_id']
    with env[0].store._conn() as c:
        c.execute("UPDATE plan_occurrences SET state='running',token='live',lease_until=? WHERE occurrence_id=?",
                  (to_utc_iso(env[2][0]+timedelta(minutes=5)), oid))
    env[1].act(UID, TID, p['plan_id'], 'resume')
    with env[0].store._conn() as c:
        row = c.execute('SELECT state,token FROM plan_occurrences WHERE occurrence_id=?', (oid,)).fetchone()
        assert tuple(row) == ('running', 'live')


def test_ordinary_weekday_preference_stays_in_conversation(env):
    req = MessageRequest(user_id=UID, tenant_id=TID, message='工作日午餐喜欢清淡的', message_id='ordinary')
    assert env[1].handle_message('chat', req, req.message_id) is None
    assert env[1].list(UID, TID) == []
