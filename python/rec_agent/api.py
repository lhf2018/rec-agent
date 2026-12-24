from __future__ import annotations

from pathlib import Path
from contextlib import asynccontextmanager
import asyncio
import logging

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from rec_agent.models import CreateTaskRequest, FeedbackRequest, MessageRequest, MemoryPatch
from rec_agent.conversation import ConversationService
from rec_agent.memory import MemoryPolicy
from rec_agent.timing import DeliveryPreferences
from rec_agent.service import RecommendationService

@asynccontextmanager
async def lifespan(app):
    async def run_plans():
        from rec_agent.plans import PlanService
        while True:
            try:
                await asyncio.to_thread(PlanService(service).tick)
            except Exception:
                logging.getLogger(__name__).error('personal plan scheduler tick failed')
            await asyncio.sleep(service.settings.plan_poll_seconds)
    task = asyncio.create_task(run_plans()) if service.settings.enable_plan_scheduler else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="rec-agent", version="0.1.0", lifespan=lifespan)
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


@app.get('/v1/assistant-tools')
def assistant_tools():
    import sys
    from rec_agent.assistant_tools import tool_definitions
    return {'tools': tool_definitions(), 'mcp_transport': 'stdio', 'external_data_connected': False,
            'mcp': {'name': 'zhiwei-meal-tools', 'transport': 'stdio', 'available': True,
                    'external_connection_verified': False, 'command': sys.executable,
                    'module': 'rec_agent.mcp_server', 'pythonpath': str(WEB_DIR.parent)}}


from rec_agent.proactive import PageVisit, ProactiveService


@app.post('/v1/proactive/visit')
def proactive_visit(body: PageVisit):
    return profile_call(ProactiveService(service).visit, body)


@app.post('/v1/users/{user_id}/assistant-tools/{tool_name}')
def call_assistant_tool(user_id: str, tool_name: str, arguments: dict, tenant_id: str = 't_demo'):
    from rec_agent.assistant_tools import ASSISTANT_TOOLS, MealToolkit
    if tool_name not in ASSISTANT_TOOLS:
        raise HTTPException(404, 'tool_not_found')
    return profile_call(MealToolkit(service, user_id, tenant_id).execute, tool_name, arguments)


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


from rec_agent.plans import PlanService, LunchPlanRequest, PlanAction


@app.get('/v1/users/{user_id}/plans')
def user_plans(user_id: str, tenant_id: str = 't_demo'):
    return {'plans': profile_call(PlanService(service).list, user_id, tenant_id)}


@app.post('/v1/users/{user_id}/plans')
def create_plan(user_id: str, body: LunchPlanRequest, tenant_id: str = 't_demo'):
    return profile_call(PlanService(service).create, user_id, tenant_id, body)


@app.get('/v1/users/{user_id}/plans/{plan_id}')
def get_plan(user_id: str, plan_id: str, tenant_id: str = 't_demo'):
    return profile_call(PlanService(service).get, user_id, tenant_id, plan_id)


@app.post('/v1/users/{user_id}/plans/{plan_id}/actions')
def plan_action(user_id: str, plan_id: str, body: PlanAction, tenant_id: str = 't_demo'):
    return profile_call(PlanService(service).act, user_id, tenant_id, plan_id, body.action)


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


from rec_agent.behavior import UserEvent, LearningSettings, PreferenceAction


def profile_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except PermissionError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.post('/v1/user-events')
def record_user_event(body: UserEvent):
    return profile_call(service.behavior.record, body)


@app.get('/v1/users/{user_id}/events')
def user_events(user_id: str, tenant_id: str = 't_demo', start: str | None = None,
                end: str | None = None, event_type: str | None = None):
    from rec_agent.timeutil import to_utc
    if any(v is not None and to_utc(v) is None for v in (start, end)):
        raise HTTPException(422, 'invalid_time_range')
    return {'events': profile_call(service.behavior.events, user_id, tenant_id, start=start, end=end, event_type=event_type)}


@app.get('/v1/users/{user_id}/profile')
def user_profile(user_id: str, tenant_id: str = 't_demo'):
    return profile_call(service.profiles.get, user_id, tenant_id)


@app.post('/v1/users/{user_id}/profile/rebuild')
def rebuild_profile(user_id: str, tenant_id: str = 't_demo'):
    profile_call(service.profiles.rebuild, user_id, tenant_id)
    return user_profile(user_id, tenant_id)


@app.get('/v1/users/{user_id}/preferences/{preference_id}/evidence')
def preference_evidence(user_id: str, preference_id: str, tenant_id: str = 't_demo'):
    return profile_call(service.profiles.evidence, user_id, tenant_id, preference_id)


@app.post('/v1/users/{user_id}/preferences/{preference_id}')
def preference_action(user_id: str, preference_id: str, body: PreferenceAction, tenant_id: str = 't_demo'):
    return profile_call(service.profiles.act, user_id, tenant_id, preference_id, body.action, body.value)


@app.get('/v1/users/{user_id}/learning-settings')
def learning_settings(user_id: str, tenant_id: str = 't_demo'):
    return profile_call(service.behavior.settings_for, user_id, tenant_id).model_dump()


@app.put('/v1/users/{user_id}/learning-settings')
def set_learning_settings(user_id: str, body: LearningSettings, tenant_id: str = 't_demo'):
    return profile_call(service.behavior.set_settings, user_id, tenant_id, body)


@app.delete('/v1/users/{user_id}/learning-data')
def clear_learning(user_id: str, tenant_id: str = 't_demo', raw_events: bool = False, confirm: bool = False):
    if not confirm:
        raise HTTPException(422, 'explicit_confirmation_required')
    return profile_call(service.profiles.clear, user_id, tenant_id, raw=raw_events)


@app.get('/v1/users/{user_id}/consumption-summary')
def consumption_summary(user_id: str, tenant_id: str = 't_demo', start: str | None = None, end: str | None = None):
    return profile_call(service.profiles.consumption, user_id, tenant_id, start, end)
