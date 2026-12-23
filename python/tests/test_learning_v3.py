import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from rec_agent.behavior import BehaviorService, LearningSettings, UserEvent
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.learning import confidence, learn, scope_at
from rec_agent.models import FeedbackRequest, MessageRequest, Scene
from rec_agent.profile import ProfileService
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import to_utc, to_utc_iso, utc_now

UID, TID = 'u_newcomer', 't_demo'
NOW = to_utc('2026-12-23T05:00:00Z')
SCENE = dict(scene_id='v3', trigger='refresh', occurred_at=to_utc_iso(NOW), location={'lng':121.47, 'lat':31.23})


@pytest.fixture
def env(tmp_path):
    service = RecommendationService(Catalog(), Store(tmp_path/'v3.db'), Settings(use_mock_llm=True))
    behavior = BehaviorService(service.catalog, service.store, service.settings, lambda: NOW)
    service.behavior = behavior
    service.profiles = ProfileService(behavior)
    return service


def event(env, i=0, kind='consume', merchant='m_noodle_1', **extra):
    product = env.catalog.get_merchant(merchant).products[0] if merchant else None
    data = dict(event_type=kind, user_id=UID, tenant_id=TID, merchant_id=merchant,
                event_time=to_utc_iso(NOW-timedelta(days=i)), idempotency_key=f'{kind}:{merchant}:{i}',
                metadata={'confirmed':True, 'amount':product.price} if kind=='consume' else {},
                product_id=product.product_id if kind=='consume' else None)
    data.update(extra)
    return env.behavior.record(UserEvent(**data))


def pref(env, dimension='category', value='面食'):
    return next(p for p in env.profiles.rebuild(UID,TID) if p['dimension']==dimension and p['value']==value and not p['context_scope'])


def test_event_idempotence_and_collision(env):
    first=event(env)
    second=event(env)
    assert second['duplicate'] and first['event']['event_id']==second['event']['event_id']
    with pytest.raises(ValueError,match='conflict'):
        event(env,metadata={'confirmed':True,'amount':99})
    assert len(env.behavior.events(UID,TID))==1


def test_missing_timestamp_retry_is_idempotent(env):
    body=UserEvent(user_id=UID,event_type='click',merchant_id='m_noodle_1',idempotency_key='no-time')
    first=env.behavior.record(body)
    env.behavior.clock=lambda:NOW+timedelta(seconds=4)
    assert env.behavior.record(body)['event']['event_id']==first['event']['event_id']


def test_click_never_strong_and_duplicate_clicks_capped(env):
    for i in range(20):
        event(env,kind='click',idempotency_key=str(i),metadata={'decision_id':str(i)})
    p=pref(env)
    assert p['confidence']==0 and p['evidence_count']==1 and p['status']=='insufficient'


def test_conversion_chain_takes_strongest(env):
    for kind in ('impression','click','select','favorite','order','consume'):
        event(env,kind=kind,metadata={'confirmed':True,'amount':28,'decision_id':'same'})
    p=pref(env)
    assert p['evidence_count']==1
    assert p['score']==pytest.approx(.5546,abs=.001)
    before=env.engine.run(env.snapshots.build(UID,now=NOW),Scene(**SCENE))
    event(env,kind='consume',idempotency_key='duplicate-chain',metadata={'confirmed':True,'amount':28,'decision_id':'same'})
    after=env.engine.run(env.snapshots.build(UID,now=NOW),Scene(**SCENE))
    assert {c.merchant_id:c.score_details['repetition_penalty'] for c in before.candidates}=={
        c.merchant_id:c.score_details['repetition_penalty'] for c in after.candidates}


def test_select_is_not_consumption_and_repeat_is_not_double_score(env):
    selection=event(env,kind='select')['event']
    assert env.profiles.consumption(UID,TID)['count']==0
    consumption=event(env)['event']
    before=pref(env)['score']
    event(env,kind='repeat_purchase',metadata={'target_event_id':consumption['event_id']})
    assert pref(env)['score']==before
    assert env.profiles.consumption(UID,TID)['count']==1
    assert selection['event_type']=='select'


@pytest.mark.parametrize('metadata', [{}, {'confirmed':False,'amount':28}, {'confirmed':True,'amount':-1}, {'confirmed':True,'amount':True}])
def test_consume_needs_truth_confirmation(env,metadata):
    with pytest.raises(ValueError):event(env,metadata=metadata)
    # Declaring a legacy source is not permission to bypass confirmation.
    with pytest.raises(ValueError):event(env,metadata=metadata,source='legacy')


def test_repeat_requires_real_purchase_reference(env):
    click=event(env,kind='click')['event']
    with pytest.raises(ValueError):event(env,kind='repeat_purchase',metadata={'target_event_id':click['event_id']})


def test_conflict_reduces_confidence(env):
    for i in range(5):event(env,i)
    before=pref(env)['confidence']
    event(env,6,kind='dislike')
    assert pref(env)['confidence']<before


def test_decay_and_pure_determinism(env):
    for i in range(5):event(env,i)
    events=env.behavior.events(UID,TID,active_only=True)
    a=learn(events,UID,TID,NOW,env.settings)
    b=learn(events,UID,TID,NOW+timedelta(days=21),env.settings)
    pa=next(p for p in a if p['dimension']=='category' and not p['context_scope'])
    pb=next(p for p in b if p['dimension']=='category' and not p['context_scope'])
    import math
    assert math.atanh(pb['score'])==pytest.approx(math.atanh(pa['score'])/2,abs=1e-5)
    assert pb['confidence']<pa['confidence']
    assert learn(events,UID,TID,NOW,env.settings)==a


def test_confidence_is_bounded_and_requires_independent_days():
    assert confidence([.2],[NOW],NOW,30)==0
    assert 0<confidence([2.5]*8,[NOW-timedelta(days=i) for i in range(8)],NOW,30)<=.95
    assert confidence([2,-2],[NOW,NOW],NOW,30)==0


def test_context_isolation(env):
    for i in range(3):event(env,i)
    scopes={json.dumps(p['context_scope'],sort_keys=True) for p in env.profiles.rebuild(UID,TID)}
    assert '{}' in scopes
    assert any('lunch' in s for s in scopes)
    assert all('dinner' not in s for s in scopes)
    assert scope_at('2026-12-20T04:00:00Z')['day_type']=='weekend'


@pytest.mark.parametrize('action',['reject','delete'])
def test_rejection_survives_restart_rebuild_and_new_scope(env,action):
    for i in range(5):event(env,i)
    p=pref(env)
    env.profiles.act(UID,TID,p['preference_id'],action)
    # A new dinner scope must also obey the global suppression.
    event(env,9,event_time='2026-12-22T11:00:00Z')
    restarted=ProfileService(BehaviorService(env.catalog,Store(env.store.path),env.settings,lambda:NOW))
    ps=restarted.rebuild(UID,TID)
    assert all(q['status'] in ('rejected','deleted') for q in ps if q['dimension']=='category' and q['value']=='面食')
    assert not any(q['value']=='面食' and q['dimension']=='category' for q in restarted.get(UID,TID)['preferences'])


def test_correction_and_confirmation(env):
    for i in range(3):event(env,i)
    p=pref(env)
    env.profiles.act(UID,TID,p['preference_id'],'correct','轻食')
    pid=p['preference_id']
    p=next(p for p in env.profiles.get(UID,TID)['preferences'] if p['preference_id']==pid)
    assert p['value']=='轻食' and p['source']=='confirmed'


def test_pause_learning_preserves_profile_and_ignores_new_events(env):
    for i in range(4):event(env,i)
    old=env.profiles.rebuild(UID,TID)
    env.behavior.set_settings(UID,TID,LearningSettings(learning_enabled=False))
    e=event(env,5,merchant='m_salad_1')['event']
    assert e['learnable'] is False and env.profiles.rebuild(UID,TID)==old
    env.behavior.set_settings(UID,TID,LearningSettings())
    assert not any(p['value']=='轻食' for p in env.profiles.rebuild(UID,TID))


def test_rejection_while_learning_paused(env):
    event(env)
    p=pref(env)
    env.behavior.set_settings(UID,TID,LearningSettings(learning_enabled=False))
    env.profiles.act(UID,TID,p['preference_id'],'reject')
    assert not any(q['preference_id']==p['preference_id'] for q in env.profiles.get(UID,TID)['preferences'])


def test_undo_recomputes_and_keeps_facts(env):
    for i in range(4):event(env,i)
    p=pref(env);target=p['evidence_refs'][0]
    event(env,kind='undo',merchant=None,metadata={'target_event_id':target})
    assert pref(env)['evidence_count']==3
    assert env.profiles.consumption(UID,TID)['count']==3


def test_incremental_equals_rebuild(env):
    for i in range(8):event(env,i,merchant='m_noodle_1' if i%2 else 'm_salad_1')
    stored=env.profiles._stored(UID,TID)
    assert sorted(stored,key=lambda p:p['preference_id'])==sorted(env.profiles.rebuild(UID,TID),key=lambda p:p['preference_id'])


def test_events_query_and_evidence(env):
    for i in range(6):event(env,i)
    assert len(env.behavior.events(UID,TID,start=to_utc_iso(NOW-timedelta(days=2)),event_type='consume'))==3
    p=pref(env)
    evidence=env.profiles.evidence(UID,TID,p['preference_id'])
    assert {e['event_id'] for e in evidence['events']}==set(p['evidence_refs'])
    assert str(p['evidence_count']) in evidence['explanation']


def test_owner_checks_and_target_isolation(env):
    e=event(env)['event']
    with pytest.raises(PermissionError):env.behavior.events(UID,'other')
    with pytest.raises(PermissionError):event(env,kind='undo',user_id='u_budget',metadata={'target_event_id':e['event_id']})
    with pytest.raises(ValueError):event(env,product_id='p_salad_1')
    with pytest.raises(PermissionError):event(env,session_id='not-owned',idempotency_key='other-session')


def test_concurrent_feedback_single_event(env):
    body=UserEvent(user_id=UID,event_type='select',merchant_id='m_noodle_1',idempotency_key='parallel')
    with ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(lambda _:env.behavior.record(body),range(16)))
    assert sum(not r['duplicate'] for r in results)==1
    assert len(env.behavior.events(UID,TID))==1


def test_interest_change_and_unknown_dimensions(env):
    for i in range(10,18):event(env,i,merchant='m_spicy_1')
    for i in range(6):event(env,i,merchant='m_salad_1')
    changes=env.profiles.changes(UID,TID)
    assert changes['sufficient']
    assert next(x for x in changes['items'] if x['category']=='轻食')['delta']>0
    assert next(x for x in changes['items'] if x['category']=='香锅')['delta']<0
    assert 'budget_sensitivity' in env.profiles.get(UID,TID)['unknown_dimensions']


def test_clear_results_and_raw_events(env):
    for i in range(5):event(env,i)
    env.profiles.clear(UID,TID)
    assert env.behavior.events(UID,TID)
    assert not env.profiles.get(UID,TID)['preferences']
    env.profiles.clear(UID,TID,raw=True)
    assert not env.behavior.events(UID,TID)


def test_legacy_migration_is_repeatable(env):
    payload={'request':{'user_id':UID,'tenant_id':TID},'merchants':[]}
    env.store.save_task('old',TID,UID,'old','succeeded',payload)
    env.store.add_feedback('old',UID,'m_noodle_1','click',to_utc_iso(NOW))
    with env.store._conn() as c:
        c.execute('DELETE FROM schema_migrations WHERE version=3')
    store=Store(env.store.path)
    Store(env.store.path)
    with store._conn() as c:
        assert c.execute("SELECT count(*) FROM user_events WHERE event_id LIKE 'legacy_%'").fetchone()[0]==1


def test_ranker_uses_learning_privacy_and_hard_filters(env):
    from rec_agent.memory import MemoryPolicy
    for i in range(10):event(env,i,merchant='m_salad_1')
    snap=env.snapshots.build(UID,now=NOW)
    snap.user_initiated=True
    output=env.engine.run(snap,Scene(**SCENE))
    assert any(c.score_details.get('preference_score',0)+c.score_details.get('context_score',0)>0 for c in output.candidates)
    assert next(c for c in output.candidates if c.merchant_id=='m_salad_1').score_details['ranking_preference_ids']
    env.behavior.set_settings(UID,TID,LearningSettings(personalization_enabled=False))
    off=env.snapshots.build(UID,now=NOW)
    assert not off.learned_personalization
    assert not any(c.score_details['applied'] for c in env.engine.run(off,Scene(**SCENE)).candidates)
    env.behavior.set_settings(UID,TID,LearningSettings())
    MemoryPolicy(env.store).propose(UID,TID,{'memory_type':'constraint','source':'user_explicit','content':{'key':'blocked_merchants','value':['m_salad_1']}},trusted=True)
    constrained=env.snapshots.build(UID,now=NOW)
    assert 'm_salad_1' not in {c.merchant_id for c in env.engine.run(constrained,Scene(**SCENE)).candidates}


def test_profile_tools_cannot_fabricate_writes(env):
    from rec_agent.runtime.personal_tools import PersonalToolGateway
    env.store.save_session('s',UID,TID,{})
    env.store.create_run('r',TID,UID,'conversation','test',utc_now()+timedelta(minutes=1),'s')
    env.runtime.transition('r','context_ready','test')
    env.runtime.transition('r','model_turn','test')
    g=PersonalToolGateway(env,'r',UID,TID,'你好','m')
    assert g.execute('set_learning_privacy',{'learning_enabled':False})['reason']=='explicit_user_evidence_required'
    assert env.behavior.settings_for(UID,TID).learning_enabled


def test_natural_language_and_sse_profile(env):
    from rec_agent.conversation import ConversationService
    for i in range(5):event(env,i)
    c=ConversationService(env)
    def say(text):return c.message('chat',MessageRequest(user_id=UID,tenant_id=TID,message=text,scene=SCENE))
    assert '独立证据' in say('你觉得我喜欢吃什么？')['reply']
    assert '独立证据' in say('你为什么觉得我喜欢面食？')['reply']
    assert '已更新' in say('我其实不喜欢面食')['reply']
    assert not any(p['dimension']=='category' and p['value']=='面食' for p in env.profiles.get(UID,TID)['preferences'])
    assert '已更新' in say('把我对面食的偏好改成轻食')['reply']
    assert any(p['value']=='轻食' and p['source']=='confirmed' for p in env.profiles.get(UID,TID)['preferences'])
    assert '已更新' in say('关闭行为学习')['reply']
    assert not env.behavior.settings_for(UID,TID).learning_enabled


def test_http_profile_privacy_confirmation_and_sse(env,monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api,'service',env)
    client=TestClient(api.app)
    assert client.get(f'/v1/users/{UID}/profile?tenant_id=bad').status_code==404
    assert client.delete(f'/v1/users/{UID}/learning-data').status_code==422
    assert client.get(f'/v1/users/{UID}/events?start=garbage').status_code==422
    r=client.post('/v1/sessions/http/messages/stream',json={'user_id':UID,'tenant_id':TID,'message':'你觉得我喜欢吃什么？'})
    assert r.status_code==200 and 'event: result' in r.text and '暂无足够' in r.text


def test_temporary_requirements_leave_no_preferences(env):
    from rec_agent.conversation import ConversationService
    result=ConversationService(env).message('temp',MessageRequest(user_id=UID,tenant_id=TID,message='我只是今天想吃清淡的',scene=SCENE))
    assert not env.profiles.get(UID,TID)['preferences']
    assert result['recommendation'] is not None


def test_final_runtime_applies_rank_and_trace(env):
    from rec_agent.conversation import ConversationService
    for i in range(8):event(env,i,merchant='m_salad_1')
    result=ConversationService(env).message('rank',MessageRequest(user_id=UID,tenant_id=TID,message='推荐午餐，40元以内',scene=SCENE))
    rec=result['recommendation']
    assert rec['metrics']['personalization_applied']
    assert rec['source']=='personalized_ranker'
    assert rec['merchants'][0]['score_details']['final_score']>=rec['merchants'][-1]['score_details']['final_score']
    trace=env.get_trace(rec['task_id'])
    assert any(e['kind']=='personalization_decision' for e in trace['events'])


def test_feedback_compatibility_and_owner(env):
    from rec_agent.conversation import ConversationService
    r=ConversationService(env).message('f',MessageRequest(user_id=UID,tenant_id=TID,message='今天想吃面食',scene=SCENE))['recommendation']
    mid=r['merchants'][0]['merchant_id']
    assert not env.feedback(r['task_id'],FeedbackRequest(event_type='select',merchant_id=mid,user_id='u_budget'))['ok']
    a=env.feedback(r['task_id'],FeedbackRequest(event_type='select',merchant_id=mid))
    b=env.feedback(r['task_id'],FeedbackRequest(event_type='select',merchant_id=mid))
    assert a['ok'] and b['duplicate']


def test_do_not_learn_consumption_still_in_factual_summary(env):
    event(env,learn=False)
    assert env.profiles.consumption(UID,TID)['count']==1
    assert not env.profiles.get(UID,TID)['preferences']


def test_invalid_config_and_ranges(env):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):Settings(preference_half_lives={'taste':0})
    with pytest.raises(ValidationError):Settings(behavior_weights={'click':float('inf')})
    with pytest.raises(ValueError):env.profiles.consumption(UID,TID,start='invalid')


def test_feature_flag_cold_start_and_insufficient_candidates(env):
    settings=env.settings.model_copy(update={'enable_behavior_learning':False})
    disabled=BehaviorService(env.catalog,env.store,settings,lambda:NOW)
    recorded=disabled.record(UserEvent(user_id=UID,event_type='select',merchant_id='m_noodle_1',idempotency_key='disabled'))
    assert recorded['ok'] and recorded['event']['learnable'] is False
    snap=env.snapshots.build(UID,now=NOW)
    baseline=env.engine.run(snap,Scene(**SCENE))
    assert baseline.candidates and not any(c.score_details['applied'] for c in baseline.candidates)
    snap.hard.budget_max=1
    assert not env.engine.run(snap,Scene(**SCENE)).candidates


def test_negative_projection_reverts_on_undo(env):
    negative=event(env,kind='not_interested')['event']
    assert 'm_noodle_1' in env.snapshots.build(UID,now=NOW).hard.not_interested_merchants
    event(env,kind='undo',metadata={'target_event_id':negative['event_id']})
    assert 'm_noodle_1' not in env.snapshots.build(UID,now=NOW).hard.not_interested_merchants


def test_long_term_simulator_reproducibility_and_denominators(tmp_path):
    from eval.long_term_runner import run_case
    case={'id':'test','name':'test','category':'面食'}
    a=run_case(case,'D',7,42,tmp_path)
    second=tmp_path/'second';second.mkdir()
    b=run_case(case,'D',7,42,second)
    strip=lambda run:[{k:v for k,v in row.items() if k!='latency_ms'} for row in run['rows']]
    assert strip(a)==strip(b)
    assert a['metrics']['denominators']['decisions']==7
    assert a['metrics']['hard_constraint_violation_rate']==0
    assert a['metrics']['correction_effectiveness'] is None


def test_live_protocol_and_mock_share_final_personalized_ranking(env):
    from rec_agent.models import CreateTaskRequest
    from rec_agent.testing.fake_llm import FakeLLMServer
    from rec_agent.memory import MemoryPolicy
    for i in range(8):event(env,i,merchant='m_salad_1')
    assert MemoryPolicy(env.store).propose(UID,TID,{'memory_type':'constraint','source':'user_explicit',
        'content':{'key':'dietary_forbid','value':['辣']}},trusted=True)['ok']
    context={'message':'午餐','session_id':None}
    first=env.create_task(CreateTaskRequest(user_id=UID,scene=Scene(**SCENE)),context=context)
    server=FakeLLMServer();server.start()
    try:
        settings=env.settings.model_copy(update={'use_mock_llm':False,'llm_api_key':'fake',
            'llm_base_url':server.base_url,'llm_model':'fake-smoke','force_route':'DIRECT'})
        service=RecommendationService(Catalog(),env.store,settings)
        scene=Scene(**{**SCENE,'scene_id':'live-ranked'})
        # Avoid original proactive delivery suppression while keeping identical facts.
        second=service.create_task(CreateTaskRequest(user_id=UID,scene=scene),context=context)
        assert second.metrics['model_calls']>=1
        assert second.source==first.source=='personalized_ranker'
        assert [m.merchant_id for m in first.merchants]==[m.merchant_id for m in second.merchants]
        assert all('辣' not in service.catalog.get_merchant(m.merchant_id).tags for m in second.merchants)
    finally:server.stop()


def test_confirming_negative_preference_keeps_negative_direction(env):
    for i in range(5):event(env,i,kind='dislike')
    p=pref(env)
    assert p['score']<0
    env.profiles.act(UID,TID,p['preference_id'],'confirm')
    confirmed=pref(env)
    assert confirmed['source']=='confirmed' and confirmed['confidence']==1
    assert confirmed['score']<0
    assert '倾向避免' in env.profiles.describe(confirmed)
