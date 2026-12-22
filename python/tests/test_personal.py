import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.memory import MemoryPolicy
from rec_agent.models import FeedbackRequest, MessageRequest, RecommendedMerchant
from rec_agent.runtime.registry import ToolRegistry
from rec_agent.runtime.state import RunRuntime
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import to_utc_iso, utc_now


UID = 'u_noodle_regular'
SCENE = {'scene_id': 'personal', 'trigger': 'refresh', 'occurred_at': '2026-12-22T12:00:00Z',
         'location': {'lng': 121.47, 'lat': 31.23}}


@pytest.fixture
def svc(tmp_path):
    return RecommendationService(Catalog(), Store(tmp_path / 'personal.db'),
                                 Settings(use_mock_llm=True, similar_suppress_minutes=0))


def say(svc, text, sid='session', **kwargs):
    return ConversationService(svc).message(sid, MessageRequest(
        tenant_id='t_demo', user_id=kwargs.pop('user_id', UID), message=text, **kwargs))


def seed(svc, key='preferred_tags', value=None, typ='preference', source='user_explicit', **kwargs):
    return MemoryPolicy(svc.store).propose(UID, 't_demo', dict(
        memory_type=typ, content={'key': key, 'value': value or ['清淡']}, source=source, **kwargs), trusted=True)


def test_state_transitions_persist_and_reject(svc):
    store = svc.store
    store.create_run('r', 't_demo', UID, 'generic', 'goal', utc_now() + timedelta(seconds=30))
    rt = RunRuntime(store)
    rt.transition('r', 'context_ready', 'test')
    rt.transition('r', 'awaiting_user', 'question', pending=['what?'])
    reopened = Store(store.path)
    assert reopened.get_run('r')['pending'] == ['what?']
    with pytest.raises(ValueError, match='illegal_transition'):
        RunRuntime(reopened).transition('r', 'completed', 'illegal')
    assert reopened.run_events('r')[-1]['kind'] == 'transition_rejected'
    assert reopened.get_run('r')['state'] == 'awaiting_user'


def test_resume_after_restart_and_idempotency(svc):
    first = say(svc, '帮我推荐', message_id='first')
    assert first['state'] == 'awaiting_user'
    svc2 = RecommendationService(Catalog(), Store(svc.store.path), svc.settings)
    second = say(svc2, '清淡', scene=SCENE, message_id='answer')
    assert second['run_id'] == first['run_id']
    assert second['state'] == 'completed'
    assert second['recommendation']['merchants']
    assert say(svc2, '清淡', scene=SCENE, message_id='answer') == second
    assert len(svc.store.session_messages('session')) == 4


def test_correction_recommendation_explanation_and_refresh(svc):
    correction = say(svc, '以后别推辣的')
    assert correction['state'] == 'completed'
    memories = svc.store.list_memories(UID)
    assert len(memories) == 1 and memories[0]['source'] == 'user_explicit'
    first = say(svc, '今天想吃清淡的', scene=SCENE)
    result = first['recommendation']
    assert result['merchants']
    for m in result['merchants']:
        assert '辣' not in svc.catalog.get_merchant(m['merchant_id']).tags
        assert memories[0]['memory_id'] in m['memory_ids']
    explanation = say(svc, '为什么推荐这家')
    events = svc.store.run_events(explanation['run_id'])
    event = next(e for e in events if e['kind'] == 'explanation')
    assert event['evidence_ids'] and event['memory_ids']
    assert all(e in explanation['reply'] for e in event['evidence_ids'])
    changed = say(svc, '换一批')['recommendation']
    assert not ({m['merchant_id'] for m in result['merchants']} &
                {m['merchant_id'] for m in changed['merchants']})
    assert all('辣' not in svc.catalog.get_merchant(m['merchant_id']).tags for m in changed['merchants'])


def test_click_only_episodic(svc):
    result = say(svc, '想吃面食', scene=SCENE)['recommendation']
    svc.feedback(result['task_id'], FeedbackRequest(event_type='click', merchant_id=result['merchants'][0]['merchant_id']))
    memories = svc.store.list_memories(UID)
    assert memories and all(m['memory_type'] == 'episodic' for m in memories)


def test_conflicts_and_invalid_proposals(svc):
    old = seed(svc, source='behavior_inferred')
    new = seed(svc, value=['面食'])
    assert new['ok']
    assert svc.store.get_memory(UID, 't_demo', old['memory_id'])['status'] == 'superseded'
    assert not seed(svc, value=['汉堡'], source='behavior_inferred')['ok']
    p = {'memory_type': 'constraint', 'source': 'user_explicit',
         'content': {'key': 'dietary_forbid', 'value': ['辣']}}
    assert not MemoryPolicy(svc.store).propose(UID, 't_demo', p, message='你好')['ok']
    assert not MemoryPolicy(svc.store).propose(UID, 't_demo', dict(p, user_id='other'), message='以后别推辣的')['ok']
    assert len(svc.store.list_memories(UID)) == 1


def test_expired_deleted_context_and_guard(svc):
    a = seed(svc)
    snapshot = svc.snapshots.build(UID)
    assert svc.guard.validate_memory_refs([a['memory_id']], snapshot)
    assert not svc.guard.validate_memory_refs(['mem_missing'], snapshot)
    assert not svc.guard.validate_memory_refs([a['memory_id']], svc.snapshots.build('u_budget'))
    svc.store.memory_status(UID, 't_demo', a['memory_id'], 'deleted')
    assert not svc.guard.validate_memory_refs([a['memory_id']], snapshot)
    assert not svc.snapshots.build(UID).memory_context
    b = seed(svc, expires_at=to_utc_iso(utc_now() + timedelta(hours=1)))
    with svc.store._conn() as c:
        c.execute('UPDATE memories SET expires_at=? WHERE memory_id=?',
                  (to_utc_iso(utc_now() - timedelta(seconds=1)), b['memory_id']))
    assert not svc.snapshots.build(UID).memory_context
    from rec_agent.models import Scene
    out = svc.engine.run(snapshot, Scene.model_validate(SCENE))
    draft = svc._rule_engine_result(out.baseline)
    draft[0].memory_ids = ['mem_missing']
    gr = svc.guard.validate_submission(draft, {c.merchant_id for c in out.candidates},
        {c.merchant_id: c for c in out.candidates}, svc.guard.build_evidence_index(out.candidates), snapshot=snapshot)
    assert 'invalid_memory_reference:' + draft[0].merchant_id in gr.errors


def test_memory_api_and_session_isolation(svc, monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api, 'service', svc)
    client = TestClient(api.app)
    say(svc, '以后别推辣的')
    mid = client.get(f'/v1/users/{UID}/memories').json()['memories'][0]['memory_id']
    assert client.get('/v1/users/u_budget/memories').json()['memories'] == []
    assert client.patch(f'/v1/users/u_budget/memories/{mid}', json={'content': {'key': 'dietary_forbid', 'value': ['蛋']}}).status_code == 404
    assert client.delete(f'/v1/users/u_budget/memories/{mid}').status_code == 404
    edited = client.patch(f'/v1/users/{UID}/memories/{mid}', json={'content': {'key': 'dietary_forbid', 'value': ['蛋']}})
    assert edited.status_code == 200
    new_id = edited.json()['memory_id']
    assert svc.store.get_memory(UID, 't_demo', mid)['status'] == 'superseded'
    assert client.delete(f'/v1/users/{UID}/memories/{new_id}').status_code == 200
    assert client.get(f'/v1/users/{UID}/memories').json()['memories'] == []
    with pytest.raises(PermissionError):
        say(svc, '清淡', user_id='u_budget')
    other = say(svc, '帮我推荐', sid='other', user_id='u_budget')
    assert other['state'] == 'awaiting_user'
    assert client.get('/v1/runs/' + other['run_id'], params={'user_id': UID}).status_code == 404


@pytest.mark.parametrize('name,args', [('hack', {}), ('ask_user', {'question': 1}),
    ('ask_user', {'question': 'hello', 'user_id': 'other'}), ('search_memory', {'memory_type': 'bad'}),
    ('get_exposure_history', {'limit': 100}), ('get_merchant_detail', {'merchant_id': []}),
    ('propose_memory_update', {'memory_type': 'bad'})])
def test_tool_schema(name, args):
    assert ToolRegistry().validate_args(name, args)


def test_opt_out_active_request_does_not_restore_push(svc):
    out = say(svc, '想吃面食', sid='opt', user_id='u_opt_out', scene=SCENE)
    assert out['recommendation']['merchants']
    from rec_agent.models import CreateTaskRequest
    result = svc.create_task(CreateTaskRequest(user_id='u_opt_out', scene=SCENE))
    assert result.decision_reason_code == 'not_authorized'


def test_gateway_deadline_and_whitelist(svc):
    from rec_agent.runtime.personal_tools import PersonalToolGateway
    svc.store.create_run('expired', 't_demo', UID, 'conversation', '', utc_now() - timedelta(seconds=1))
    gateway = PersonalToolGateway(svc, 'expired', UID, 't_demo', '以后别推辣的', 'msg')
    assert not gateway.execute('search_memory', {})['ok']
    assert not gateway.execute('hack', {})['ok']
    assert not svc.store.list_memories(UID)


def test_additional_constraint_cannot_remove_previous(svc):
    first = seed(svc, key='dietary_forbid', value=['蛋'], typ='constraint')
    say(svc, '以后别推辣的')
    assert set(svc.snapshots.build(UID).hard.dietary_forbid) >= {'蛋', '辣'}
    assert svc.store.get_memory(UID, 't_demo', first['memory_id'])['status'] == 'superseded'


def test_real_session_tools_use_validated_proposals(svc):
    from rec_agent.llm import LLMResponse, ToolCall
    class FakeClient:
        def complete(self, messages, **kwargs):
            assert messages[0]['role'] == 'system'
            assert 'ask_user' in {t['function']['name'] for t in kwargs['tools']}
            if any(m['role'] == 'tool' for m in messages):
                return LLMResponse(tool_calls=[ToolCall('done', 'finish_response', {'intent': 'correct'})])
            return LLMResponse(tool_calls=[ToolCall('1', 'propose_memory_update', {
                'memory_type': 'constraint', 'source': 'user_explicit',
                'content': {'key': 'dietary_forbid', 'value': ['蛋']}}),
                ToolCall('2', 'interpret_message', {'intent': 'correct'})])
    svc.settings.use_mock_llm = False
    svc.loop.llm = FakeClient()
    answer = say(svc, '以后别推辣的')
    assert answer['state'] == 'completed'
    assert svc.store.list_memories(UID)[0]['content']['value'] == ['辣']
    assert any(e['kind'] == 'memory_proposal' and not e['result']['ok']
               for e in svc.store.run_events(answer['run_id']))


def test_concurrent_task_idempotency(svc):
    from concurrent.futures import ThreadPoolExecutor
    from rec_agent.models import CreateTaskRequest
    req = CreateTaskRequest(user_id=UID, scene=SCENE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: svc.create_task(req), range(2)))
    assert results[0].task_id == results[1].task_id
    assert svc.store.count_deliveries_since(UID, utc_now() - timedelta(minutes=1)) == 1


def test_state_is_visible_during_model_call(svc):
    from rec_agent.models import CreateTaskRequest
    original = svc.loop.run
    def inspect(*args, **kwargs):
        run = Store(svc.store.path).get_run(kwargs['trace'].run_id)
        assert run and run['state'] == 'context_ready'
        return original(*args, **kwargs)
    svc.loop.run = inspect
    svc.create_task(CreateTaskRequest(user_id=UID, scene=SCENE))


def test_instruction_and_deleted_memory_explanation(svc):
    say(svc, '以后不要频繁打扰我')
    assert svc.store.list_memories(UID)[0]['memory_type'] == 'instruction'
    say(svc, '以后别推辣的')
    rec = say(svc, '想吃清淡', scene=SCENE)['recommendation']
    memory_id = next(m['memory_id'] for m in svc.store.list_memories(UID) if m['memory_type'] == 'constraint')
    assert any(memory_id in m['memory_ids'] for m in rec['merchants'])
    svc.store.memory_status(UID, 't_demo', memory_id, 'deleted')
    explained = say(svc, '为什么推荐这家')
    assert memory_id not in explained['reply']
    event = next(e for e in svc.store.run_events(explained['run_id']) if e['kind'] == 'explanation')
    assert not event['memory_ids']


def test_new_constraint_ttl_does_not_shorten_old(svc):
    seed(svc, key='dietary_forbid', value=['蛋'], typ='constraint')
    assert seed(svc, key='dietary_forbid', value=['辣'], typ='constraint',
                expires_at=to_utc_iso(utc_now() + timedelta(hours=1)))['ok']
    memory = svc.store.list_memories(UID)[0]
    assert memory['expires_at'] is None
    assert set(memory['content']['value']) == {'蛋', '辣'}


def test_clarification_preserves_intermediate_need(svc):
    first = say(svc, '帮我推荐')
    second = say(svc, '清淡')
    assert second['state'] == 'awaiting_user'
    result = say(svc, '就在这里', scene=SCENE)
    assert result['run_id'] == first['run_id']
    assert result['recommendation']['merchants']
    assert svc.store.get_session('session', UID, 't_demo')['intent'] == '清淡'


def test_repeated_constraint_proposal_after_union_is_idempotent(svc):
    seed(svc, key='dietary_forbid', value=['蛋'], typ='constraint')
    proposal = {'memory_type': 'constraint', 'source': 'user_explicit',
                'content': {'key': 'dietary_forbid', 'value': ['辣']}}
    policy = MemoryPolicy(svc.store)
    a = policy.propose(UID, 't_demo', proposal, message='以后别推辣的', evidence_ref='message')
    b = policy.propose(UID, 't_demo', proposal, message='以后别推辣的', evidence_ref='message')
    assert a['memory_id'] == b['memory_id']
    assert len(svc.store.list_memories(UID, status='superseded')) == 1


def test_product_invalid_memory_is_rejected(svc):
    from rec_agent.models import Scene
    snapshot = svc.snapshots.build(UID)
    out = svc.engine.run(snapshot, Scene.model_validate(SCENE))
    drafts = svc._rule_engine_result(out.baseline[:1])
    product = drafts[0].products[0]
    product.memory_ids = ['mem_missing']
    gr = svc.guard.validate_submission(drafts, {c.merchant_id for c in out.candidates},
        {c.merchant_id: c for c in out.candidates}, svc.guard.build_evidence_index(out.candidates), snapshot=snapshot)
    assert not gr.merchants and 'invalid_memory_reference:' + product.product_id in gr.errors
