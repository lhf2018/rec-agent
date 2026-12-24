"""Persisted sessions. Intent proposals use deterministic Mock or OpenAI tools."""
import json
import uuid
from datetime import timedelta

from rec_agent.memory import explicit_content
from rec_agent.models import CreateTaskRequest, Scene
from rec_agent.runtime.personal_tools import PersonalToolGateway
from rec_agent.timeutil import to_utc_iso, utc_now, to_utc
from rec_agent.understanding import interpret
from rec_agent.runtime.conversation_loop import ConversationLoop


INTENTS = ('need', 'refresh', 'explain', 'correct', 'clarify')


def mock_intent(message):
    if explicit_content(message) or any(w in message for w in ('以后', '记住', '不要再')):
        return 'correct'
    if any(w in message for w in ('为什么', '原因', '理由')):
        return 'explain'
    if any(w in message for w in ('换一批', '换一家', '换几家')):
        return 'refresh'
    if message.strip() in ('推荐', '帮我推荐', '吃什么', '你好', '帮我选'):
        return 'clarify'
    return 'need'


class ConversationService:
    def __init__(self, recommendation_service):
        self.svc = recommendation_service
        self.store = self.svc.store

    def message(self, session_id, req):
        return self._message(session_id, req)

    def validate_request(self, session_id, req):
        """Read-only HTTP preflight, before SSE response headers are sent."""
        user = self.svc.catalog.get_user(req.user_id)
        if not user or user.tenant_id != req.tenant_id:
            raise PermissionError('user_not_found')
        session = self.store.get_session(session_id, req.user_id, req.tenant_id)
        task_id = req.task_id or session.get('task_id')
        if task_id:
            task = self.svc.get_task(task_id)
            owner = (task or {}).get('request', {})
            if owner.get('user_id') != req.user_id or owner.get('tenant_id') != req.tenant_id:
                raise PermissionError('task_owner_mismatch')
        if req.message_id:
            with self.store._conn() as conn:
                row = conn.execute('SELECT session_id,content FROM messages WHERE message_id=?',
                                   (req.message_id,)).fetchone()
            if row and (row['session_id'] != session_id or row['content'] != req.message):
                raise ValueError('message_id_conflict')

    def _message(self, sid, req):
        raw_message = req.message
        user = self.svc.catalog.get_user(req.user_id)
        if not user or user.tenant_id != req.tenant_id:
            raise PermissionError('user_not_found')
        session = self.store.get_session(sid, req.user_id, req.tenant_id)
        history = self.store.session_messages(sid)
        mid = req.message_id or 'msg_' + uuid.uuid4().hex
        for row in history:
            if row['message_id'] == mid:
                if row['content'] != req.message:
                    raise ValueError('message_id_conflict')
                return json.loads(row['response'])
        # A globally reused message id must never collide across sessions.
        with self.store._conn() as c:
            if c.execute('SELECT 1 FROM messages WHERE message_id=?', (mid,)).fetchone():
                raise ValueError('message_id_conflict')
        from rec_agent.plans import PlanService
        plan_response = PlanService(self.svc).handle_message(sid, req, mid)
        if plan_response is not None:
            return plan_response
        from rec_agent.assistant_tools import plan_assistant_tool, render_assistant_tool
        utility_plan = plan_assistant_tool(self.svc, req.message, req.scene or session.get('scene'),
                                          self.svc.get_task(req.task_id or session.get('task_id')))
        parsed = interpret('' if utility_plan else req.message, task=self.svc.get_task(req.task_id or session.get('task_id')))
        saved_expiry = to_utc(session.get('intent_expires_at'))
        if saved_expiry and saved_expiry <= utc_now():
            for k in ('intent', 'budget_max', 'temporary_forbid'):
                session.pop(k, None)
        incoming_topic = parsed['topic']
        if parsed['budget_max'] is not None:
            session['budget_max'] = parsed['budget_max']
        if parsed['temporary_forbid']:
            session['temporary_forbid'] = list(dict.fromkeys(session.get('temporary_forbid', []) + parsed['temporary_forbid']))
        if incoming_topic or parsed['budget_max'] is not None or parsed['temporary_forbid']:
            session['intent_expires_at'] = parsed['expires_at']
        if incoming_topic:
            session['intent'] = incoming_topic
        if req.scene:
            session['scene'] = req.scene.model_dump(mode='json')
        task_id = req.task_id or session.get('task_id')
        task = self.svc.get_task(task_id) if task_id else None
        if task_id and (not task or task.get('request', {}).get('user_id') != req.user_id or
                        task.get('request', {}).get('tenant_id') != req.tenant_id):
            raise PermissionError('task_owner_mismatch')
        deadline = utc_now() + timedelta(milliseconds=self.svc.settings.task_timeout_ms)
        run = self.store.get_run(session.get('pending_run', ''))
        resuming = bool(run and run['state'] == 'awaiting_user')
        if resuming:
            rid = run['run_id']
            self.svc.runtime.transition(rid, 'context_ready', 'user_answer', pending=[], deadline_at=deadline)
            original_message = run['goal'] + '\n' + req.message
        else:
            rid = 'run_' + uuid.uuid4().hex
            original_message = req.message
            self.store.create_run(rid, req.tenant_id, req.user_id, 'conversation', req.message, deadline, sid)
            self.svc.runtime.transition(rid, 'context_ready', 'session_loaded')
        # Persist ownership and a claim before model/tool side effects. A duplicate
        # message returns this in-progress response rather than executing twice.
        with self.store._conn() as conn:
            self.store.save_session(sid, req.user_id, req.tenant_id, session)
            previous = conn.execute('SELECT session_id,content,response FROM messages WHERE message_id=?', (mid,)).fetchone()
            if previous:
                if previous['session_id'] != sid or previous['content'] != raw_message:
                    raise ValueError('message_id_conflict')
                return json.loads(previous['response'])
            self.store.save_message(mid, sid, 'user', raw_message, {
                'session_id': sid, 'run_id': rid, 'state': 'received',
                'reply': '处理中', 'recommendation': None, 'message_id': mid})
        snap = self.svc.snapshots.build(req.user_id, message=req.message)
        if not snap.allow_personalized:
            snap.memory_context = [m for m in snap.memory_context if m['memory_type'] == 'constraint']
            snap.used_memory_ids = [m['memory_id'] for m in self.store.list_memories(req.user_id, req.tenant_id, memory_type='constraint')]
        self.store.run_event(rid, 'context', session_id=sid, memory_ids=snap.used_memory_ids,
                             history_message_ids=[h['message_id'] for h in history[-10:]])
        self.svc.runtime.transition(rid, 'model_turn', 'interpret_message')
        if resuming and explicit_content(original_message):
            req = req.model_copy(update={'message': original_message})
        parsed = interpret('' if utility_plan else req.message, task=task)
        gateway = PersonalToolGateway(self.svc, rid, req.user_id, req.tenant_id, req.message, mid,
                                      evidence_proposals=parsed['proposals'])
        if utility_plan:
            intent, fallback = parsed['intent'], None
            metrics = {'model_calls': 0, 'planner_turns': 0, 'tool_calls': 0, 'total_tokens': 0}
        else:
            intent, fallback, metrics = ConversationLoop(self.svc).run(
                gateway, snap, history, req.message, parsed['intent'], interpretation=parsed)
        # Deterministic evidence, scope and ambiguity checks outrank model classification.
        if (parsed['proposals'] or parsed['question'] or parsed['topic'] or parsed['budget_max'] is not None
                or parsed['temporary_forbid'] or parsed['intent'] in ('refresh', 'explain')):
            intent = parsed['intent']
        if resuming and mock_intent(run['goal']) == 'refresh' and intent == 'need':
            intent = 'refresh'
        writes = []
        if self.store.get_run(rid)['state'] != 'awaiting_user':
            for proposal in parsed['proposals']:
                writes.append(gateway.execute('propose_memory_update', {**proposal, 'source': 'user_explicit'}))
        self.store.run_event(rid, 'user_intent', intent=intent, message_id=mid,
                             memory_updates=writes, short_term_expires_at=session.get('intent_expires_at'))
        answer, result = '', None
        from rec_agent.profile_tools import plan_profile, render_profile
        profile_plan = plan_profile(self.svc, req.user_id, req.tenant_id, req.message, task)
        if self.store.get_run(rid)['state'] == 'awaiting_user':
            answer = self.store.get_run(rid)['pending'][0]
        elif utility_plan:
            name, args = utility_plan
            observation = gateway.execute(name, args)
            answer = observation.get('question', '请补充工具所需参数。') if name == 'ask_user' else render_assistant_tool(observation)
        elif profile_plan:
            name, args = profile_plan
            observation = gateway.execute(name, args)
            answer = render_profile(name, observation, self.svc)
        elif intent == 'correct':
            if writes:
                answer = '已记住，后续推荐会遵守。' if all(w['ok'] for w in writes) else '部分偏好未保存，请查看本轮记录。'
                if any(p['content']['key'] == 'delivery_preferences' for p in parsed['proposals']):
                    answer += '主动推荐时机设置已生效；当前不会创建延后提醒。'
            else:
                answer = self._ask(gateway, parsed['question'] or '请具体说明要避免的口味或希望记住的偏好。')
        elif intent == 'explain':
            answer = self._explain(task, snap, rid)
        elif intent == 'clarify' and (parsed['question'] or not resuming):
            answer = self._ask(gateway, parsed['question'] or '你今天想吃什么口味或品类？例如清淡、面食。')
        else:
            scene = req.scene or (Scene.model_validate(session['scene']) if session.get('scene') else
                                  (Scene.model_validate(task['request']['scene']) if task else None))
            if scene is None:
                answer = self._ask(gateway, '请在下一条消息附带 scene（当前位置），再告诉我想吃什么。')
            else:
                scene = scene.model_copy(update={'scene_id': rid, 'occurred_at': to_utc_iso(utc_now())})
                short = session.get('intent') or next((w for w in ('清淡', '面食', '沙拉', '汉堡', '咖啡') if w in original_message), '')
                excluded = set(session.get('shown', [])) if intent == 'refresh' else set()
                if '最近没吃过' in req.message:
                    excluded.update(e['merchant_id'] for e in self.svc.behavior.events(req.user_id, req.tenant_id, active_only=True)
                                    if e['event_type'] == 'consume' and to_utc(e['event_time']) >= utc_now() - timedelta(days=7))
                if intent == 'refresh' and task:
                    excluded.update(m['merchant_id'] for m in task.get('merchants', []))
                    excluded.update(snap.runtime.exposure_merchant_ids)
                self.store.run_event(rid, 'recommendation_started')
                result = self.svc.create_task(CreateTaskRequest(tenant_id=req.tenant_id, user_id=req.user_id, scene=scene),
                    context={'session_id': sid, 'message': req.message, 'intent': short, 'excluded_merchants': sorted(excluded),
                             'deadline_at': deadline, 'budget_max': session.get('budget_max'),
                             'temporary_forbid': session.get('temporary_forbid', [])})
                session.update(task_id=result.task_id, intent=short, scene=scene.model_dump(mode='json'))
                session['shown'] = list(set(session.get('shown', [])) | {m.merchant_id for m in result.merchants})
                answer = '已按当前需求筛选：' + '、'.join(m.name for m in result.merchants) if result.merchants else '没有符合约束且可交付的替代结果。'
        current = self.store.get_run(rid)
        if current['state'] == 'awaiting_user':
            session['pending_run'] = rid
        else:
            session.pop('pending_run', None)
            self.svc.runtime.transition(rid, 'validating', 'validate_reply')
            self.svc.runtime.transition(rid, 'degraded' if fallback else 'completed', fallback or 'reply_delivered')
        payload = {'session_id': sid, 'run_id': rid, 'state': self.store.get_run(rid)['state'], 'reply': answer,
                   'recommendation': result.model_dump(mode='json') if result else None, 'message_id': mid,
                   'metrics': {**metrics, 'tool_calls': gateway.calls}, 'memory_updates': writes,
                   'tool_results': gateway.utility_results,
                   'short_term': {k: session[k] for k in ('intent', 'budget_max', 'temporary_forbid', 'intent_expires_at') if k in session}}
        with self.store._conn() as conn:
            self.store.save_session(sid, req.user_id, req.tenant_id, session)
            conn.execute('UPDATE messages SET response=? WHERE message_id=?', (json.dumps(payload, ensure_ascii=False), mid))
            self.store.save_message('reply_' + mid, sid, 'assistant', answer)
        return payload

    def _ask(self, gateway, question):
        result = gateway.execute('ask_user', {'question': question})
        return question if result['ok'] else '本轮预算已耗尽，请重试。'

    def _explain(self, task, snapshot, rid):
        if not task or not task.get('merchants'):
            return '还没有可解释的推荐，请先发起一次推荐。'
        lines, evidence, memory = [], [], []
        for m in task['merchants']:
            evidence.extend(m.get('evidence_ids', []))
            # Explanations may use historical context only while the memory is still valid.
            refs = m.get('memory_ids', [])
            reason = m['reason']
            if not self.svc.guard.validate_memory_refs(refs, snapshot):
                refs = []
                reason = '当时依据该次候选与场景筛选；相关历史记忆当前不可用。'
            memory.extend(refs)
            lines.append(m['name'] + '：' + reason + '（证据：' + ', '.join(m.get('evidence_ids', [])) +
                         ('；记忆：' + ', '.join(refs) if refs else '') + '）')
        self.store.run_event(rid, 'explanation', task_id=task['task_id'], evidence_ids=evidence, memory_ids=memory)
        return '\n'.join(lines)
