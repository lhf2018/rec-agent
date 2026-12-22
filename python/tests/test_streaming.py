import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.models import MessageRequest
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.streaming import stream_message, public_progress


@pytest.fixture
def svc(tmp_path):
    return RecommendationService(Catalog(), Store(tmp_path/'stream.db'), Settings(use_mock_llm=True))


def request(text='以后别推辣的', mid='stream-message'):
    return MessageRequest(tenant_id='t_demo', user_id='u_newcomer', message=text, message_id=mid,
        scene={'scene_id':'stream', 'trigger':'refresh', 'occurred_at':'2026-12-22T04:00:00Z',
               'location':{'lng':121.47, 'lat':31.23}})


def decode(frame):
    if frame.startswith(':'):
        return 'heartbeat', {}
    name, body = frame.strip().split('\n', 1)
    return name.removeprefix('event: '), json.loads(body.removeprefix('data: '))


def test_stream_reply_matches_committed_result_and_retry(svc):
    frames = [decode(f) for f in stream_message(svc, 'session', request())]
    assert frames[0][0] == 'status' and frames[0][1]['stage'] == 'received'
    result = frames[-1][1]
    assert frames[-1][0] == 'result'
    assert ''.join(d['text'] for name,d in frames if name=='reply_delta') == result['reply']
    assert any(name=='status' and d['stage']=='memory_checked' for name,d in frames)
    assert ConversationService(svc).message('session', request()) == result
    repeated = [decode(f) for f in stream_message(svc, 'session', request())]
    assert repeated[-1] == ('result', result)
    assert len(svc.store.list_memories('u_newcomer')) == 1
    assert len(svc.store.session_messages('session')) == 2


def test_progress_arrives_before_slow_work_completes(svc, monkeypatch):
    entered, release = Event(), Event()
    original = ConversationService.message
    def slow(self, sid, req):
        entered.set()
        assert release.wait(3)
        return original(self, sid, req)
    monkeypatch.setattr(ConversationService, 'message', slow)
    stream = stream_message(svc, 'slow', request(), heartbeat_seconds=.02)
    assert decode(next(stream))[1]['stage'] == 'received'
    try:
        assert next(stream).startswith(': keep-alive')
        assert entered.is_set() and not release.is_set()
    finally:
        release.set()
    frames = [decode(f) for f in stream]
    assert frames[-1][0] == 'result'


def test_stream_results_have_passed_guard(svc):
    result = [decode(f) for f in stream_message(svc, 'need', request('今天不吃辣，30元以内'))][-1][1]
    assert result['recommendation']['merchants']
    for merchant in result['recommendation']['merchants']:
        item = svc.catalog.get_merchant(merchant['merchant_id'])
        assert '辣' not in item.tags
        assert item.avg_price <= 30
    statuses = [decode(f) for f in stream_message(svc, 'why', request('为什么推荐这家', mid='why'))]
    assert statuses[-1][0] == 'result'


def test_stream_clarification_resumes_same_run(svc):
    first = [decode(f) for f in stream_message(svc, 'clarify', request('帮我推荐',mid='q'))][-1][1]
    assert first['state'] == 'awaiting_user'
    second = [decode(f) for f in stream_message(svc, 'clarify', request('清淡',mid='answer'))][-1][1]
    assert second['state'] == 'completed' and second['run_id'] == first['run_id']


def test_stream_failure_is_sanitized(svc, monkeypatch):
    def fail(*args):
        raise RuntimeError('sk-synthetic-secret provider internal response')
    monkeypatch.setattr(ConversationService, 'message', fail)
    frames = list(stream_message(svc, 'failure', request()))
    assert decode(frames[-1])[0] == 'error'
    assert 'sk-synthetic-secret' not in ''.join(frames)
    assert not any(decode(f)[0] == 'result' for f in frames)


def test_projected_progress_excludes_raw_data():
    projected = public_progress({'kind':'tool_result','tool':'search_memory','run_id':'r',
                                 'result':{'secret':'sk-synthetic-secret'}, 'arguments':{'keyword':'private'}})
    assert projected['stage'] == 'memory_checked'
    assert 'secret' not in json.dumps(projected) and 'private' not in json.dumps(projected)
    assert public_progress({'kind':'model_raw_draft','run_id':'r','text':'unchecked'}) is None


def test_detached_client_does_not_repeat_committed_work(svc, monkeypatch):
    entered, release, completed = Event(), Event(), Event()
    original = ConversationService.message
    def slow(self, sid, req):
        entered.set()
        try:
            assert release.wait(3)
            return original(self,sid,req)
        finally:
            completed.set()
    monkeypatch.setattr(ConversationService,'message',slow)
    stream=stream_message(svc,'detach',request(),heartbeat_seconds=.02)
    next(stream)
    assert next(stream).startswith(':') and entered.is_set()
    stream.close()
    release.set()
    assert completed.wait(3)
    result=original(ConversationService(svc),'detach',request())
    assert result['state']=='completed'
    assert len(svc.store.list_memories('u_newcomer'))==1


def test_request_scoped_progress_isolation(svc):
    from rec_agent.progress import observe_progress
    a, b = [], []
    def work(rid, sink):
        with observe_progress(svc.store, sink.append):
            for _ in range(5):
                svc.store.run_event(rid, 'context')
    with ThreadPoolExecutor(max_workers=2) as pool:
        one=pool.submit(work,'a',a); two=pool.submit(work,'b',b)
        one.result(); two.result()
    assert len(a)==5 and all(e['run_id']=='a' for e in a)
    assert len(b)==5 and all(e['run_id']=='b' for e in b)


def test_stream_api_compatibility_and_preflight(svc, monkeypatch):
    import rec_agent.api as api
    monkeypatch.setattr(api,'service',svc)
    client=TestClient(api.app)
    path='/v1/sessions/http/messages/stream'
    body=request().model_dump(mode='json')
    response=client.post(path,json=body)
    assert response.status_code==200
    assert response.headers['content-type'].startswith('text/event-stream')
    assert response.headers['x-accel-buffering']=='no'
    frames=[decode(f+'\n\n') for f in response.text.strip().split('\n\n')]
    result=frames[-1][1]
    assert client.post('/v1/sessions/http/messages',json=body).json()==result
    assert client.post(path,json={**body,'message':'different text'}).status_code==409
    assert client.post(path,json={**body,'user_id':'u_budget'}).status_code==404
    assert client.post(path,json={**body,'tenant_id':'other'}).status_code==404
    assert client.post(path,json={**body,'message':''}).status_code==422
    generated=client.post('/v1/sessions/generated/messages/stream',json={**body,'message_id':None})
    first=decode(generated.text.split('\n\n')[0]+'\n\n')
    assert first[1]['message_id'].startswith('msg_')


def test_real_http_first_frame_is_not_buffered(svc, monkeypatch):
    """ASGI TestClient buffers the body; verify incremental delivery over TCP."""
    import socket
    import time
    import urllib.request
    from threading import Thread
    import uvicorn
    import rec_agent.api as api
    monkeypatch.setattr(api, 'service', svc)
    entered, release = Event(), Event()
    original = ConversationService.message
    def slow(self, sid, req):
        entered.set()
        assert release.wait(5)
        return original(self, sid, req)
    monkeypatch.setattr(ConversationService, 'message', slow)
    sock=socket.socket(); sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(api.app, host='127.0.0.1', log_level='error'))
    thread=Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
    thread.start()
    try:
        deadline=time.monotonic()+5
        while not server.started and time.monotonic()<deadline:
            time.sleep(.01)
        assert server.started
        req=urllib.request.Request(f'http://127.0.0.1:{port}/v1/sessions/tcp/messages/stream',
            data=json.dumps(request().model_dump(mode='json')).encode(), headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=5) as response:
            assert response.readline().decode().strip()=='event: status'
            first=json.loads(response.readline().decode().removeprefix('data: '))
            assert first['stage']=='received' and not release.is_set()
            assert entered.wait(2)
            release.set()
            tail=response.read().decode()
            assert 'event: result\n' in tail
    finally:
        release.set()
        server.should_exit=True
        thread.join(timeout=5)
        sock.close()
