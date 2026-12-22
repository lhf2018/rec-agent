from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from rec_agent.models import CreateTaskRequest, FeedbackRequest, MessageRequest, MemoryPatch
from rec_agent.conversation import ConversationService
from rec_agent.memory import MemoryPolicy
from rec_agent.timing import DeliveryPreferences
from rec_agent.service import RecommendationService

app = FastAPI(title="rec-agent", version="0.1.0")
service = RecommendationService()

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
def index():
    index_path = WEB_DIR / "personal.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"message": "rec-agent API. See /docs"}


@app.get('/legacy')
def legacy():
    return FileResponse(WEB_DIR / 'index.html')


@app.get('/v1/client-config')
def client_config():
    return {'mode': 'mock' if service.settings.use_mock_llm else 'live',
            'model': 'mock' if service.settings.use_mock_llm else service.settings.llm_model,
            'users': [{'user_id': u.user_id, 'city': u.city} for u in service.catalog.users.values()]}


@app.get('/v1/users/{user_id}/sessions')
def user_sessions(user_id: str, tenant_id: str = 't_demo'):
    memory_owner(user_id, tenant_id)
    return {'sessions': service.store.list_sessions(user_id, tenant_id)}


@app.get('/v1/sessions/{session_id}/messages')
def session_history(session_id: str, user_id: str, tenant_id: str = 't_demo'):
    memory_owner(user_id, tenant_id)
    try:
        service.store.get_session(session_id, user_id, tenant_id)
    except PermissionError:
        raise HTTPException(404, 'session not found') from None
    import json
    messages = service.store.session_messages(session_id)
    return {'session_id': session_id, 'messages': [
        {**m, 'response': json.loads(m['response']) if m['response'] else None} for m in messages]}


@app.get('/v1/users/{user_id}/delivery-preferences')
def delivery_preferences(user_id: str, tenant_id: str = 't_demo'):
    memory_owner(user_id, tenant_id)
    snapshot = service.snapshots.build(user_id)
    return {'preferences': snapshot.delivery_preferences,
            'personalization_enabled': snapshot.allow_personalized,
            'global_cap': service.settings.freq_cap_per_day,
            'scope': 'proactive_triggers_only', 'utc_offset_minutes': snapshot.delivery_preferences['utc_offset_minutes']}


@app.put('/v1/users/{user_id}/delivery-preferences')
def set_delivery_preferences(user_id: str, body: DeliveryPreferences, tenant_id: str = 't_demo'):
    import json
    from rec_agent.timeutil import to_utc_iso
    memory_owner(user_id, tenant_id)
    result = MemoryPolicy(service.store).propose(user_id, tenant_id, {
        'memory_type': 'instruction', 'source': 'user_explicit',
        'content': {'key': 'delivery_preferences', 'value': json.dumps(body.model_dump(), sort_keys=True)},
        'evidence_ref': 'user_settings:' + to_utc_iso(),
    }, trusted=True)
    if not result['ok']:
        raise HTTPException(422, result['reason'])
    return {**result, **delivery_preferences(user_id, tenant_id)}


@app.post("/v1/recommendation-tasks")
def create_task(body: CreateTaskRequest):
    return service.create_task(body)


@app.get("/v1/recommendation-tasks/{task_id}")
def get_task(task_id: str):
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    return task


@app.get("/v1/recommendation-tasks/{task_id}/trace")
def get_trace(task_id: str):
    trace = service.get_trace(task_id)
    if not trace.get("task"):
        raise HTTPException(404, "task not found")
    return trace


@app.post("/v1/recommendations/{task_id}/feedback")
def feedback(task_id: str, body: FeedbackRequest):
    result = service.feedback(task_id, body)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "bad request"))
    return result


@app.get("/health")
def health():
    return {"ok": True}


@app.post('/v1/sessions/{session_id}/messages')
def session_message(session_id: str, body: MessageRequest):
    try:
        return ConversationService(service).message(session_id, body)
    except PermissionError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post('/v1/sessions/{session_id}/messages/stream')
def session_message_stream(session_id: str, body: MessageRequest):
    import uuid
    from rec_agent.streaming import stream_message
    body = body.model_copy(update={'message_id': body.message_id or 'msg_' + uuid.uuid4().hex})
    try:
        ConversationService(service).validate_request(session_id, body)
    except PermissionError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return StreamingResponse(stream_message(service, session_id, body), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'})


def memory_owner(user_id, tenant_id):
    user = service.catalog.get_user(user_id)
    if not user or user.tenant_id != tenant_id:
        raise HTTPException(404, 'user not found')


@app.get('/v1/users/{user_id}/memories')
def memories(user_id: str, tenant_id: str = 't_demo', memory_type: str | None = None,
             keyword: str | None = None, status: str = 'active'):
    memory_owner(user_id, tenant_id)
    if status not in ('active', 'superseded', 'deleted'):
        raise HTTPException(422, 'invalid status')
    return {'memories': service.store.list_memories(user_id, tenant_id, memory_type, keyword, status)}


@app.patch('/v1/users/{user_id}/memories/{memory_id}')
def patch_memory(user_id: str, memory_id: str, body: MemoryPatch, tenant_id: str = 't_demo'):
    memory_owner(user_id, tenant_id)
    with service.store._conn():
        old = service.store.get_memory(user_id, tenant_id, memory_id)
        if not old or old['status'] != 'active':
            raise HTTPException(404, 'memory not found')
        proposal = {k: old[k] for k in ('memory_type', 'content', 'source', 'confidence', 'expires_at', 'evidence_ref')}
        proposal.update(body.model_dump(exclude_unset=True))
        proposal.update(operation='update', memory_id=memory_id, source='user_explicit', confidence=1.0)
        result = MemoryPolicy(service.store).propose(user_id, tenant_id, proposal, trusted=True)
        if not result['ok']:
            raise HTTPException(422, result['reason'])
        return service.store.get_memory(user_id, tenant_id, result['memory_id'])


@app.delete('/v1/users/{user_id}/memories/{memory_id}')
def delete_memory(user_id: str, memory_id: str, tenant_id: str = 't_demo'):
    memory_owner(user_id, tenant_id)
    if not service.store.memory_status(user_id, tenant_id, memory_id, 'deleted'):
        raise HTTPException(404, 'memory not found')
    return {'ok': True}


@app.get('/v1/runs/{run_id}')
def get_run(run_id: str, user_id: str, tenant_id: str = 't_demo'):
    run = service.store.get_run(run_id)
    if not run or run['user_id'] != user_id or run['tenant_id'] != tenant_id:
        raise HTTPException(404, 'run not found')
    return {'run': run, 'events': service.store.run_events(run_id)}
