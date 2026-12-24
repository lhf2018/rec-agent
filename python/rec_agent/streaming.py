"""SSE for actual runtime progress and already validated, persisted replies."""
import json
from queue import Queue, Empty, Full
from threading import Event, Thread

from rec_agent.conversation import ConversationService
from rec_agent.progress import observe_progress


def encode_sse(event, data):
    return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


def public_progress(event):
    """Explicit projection: no user text, raw errors, tool arguments or secrets."""
    kind = event.get('kind')
    stage, message = None, None
    if kind == 'context':
        stage, message = 'context_ready', '已载入当前需求与有效偏好'
    elif kind == 'state_transition':
        target = event.get('next')
        stage, message = {
            'model_turn': ('model_turn', '正在理解需求，结合偏好进行判断…'),
            'validating': ('validating', '正在校验结果与推荐依据…'),
            'awaiting_user': ('awaiting_user', '需要补充一点信息，正在整理问题…'),
        }.get(target, (None, None))
    elif kind in ('tool_result', 'tool_observation'):
        stage, message = {
            'search_memory': ('memory_checked', '已完成偏好检索，正在继续判断…'),
            'propose_memory_update': ('memory_reviewed', '已完成记忆提议校验…'),
            'calculate_meal_budget': ('meal_budget', '已核算餐费预算，正在整理结果…'),
            'get_recent_meals': ('recent_meals', '已核对确认消费与撤销记录…'),
            'search_local_merchants': ('local_merchants', '已按预算与忌口筛选本地样例商家…'),
            'get_navigation_links': ('navigation_links', '已生成地图入口，尚未访问外部地图…'),
        }.get(event.get('tool'), (None, None))
    elif kind == 'recommendation_started':
        stage, message = 'selecting', '正在筛选商家，核对预算、忌口与可用商品…'
    elif kind == 'degradation':
        stage, message = 'degraded', '正在使用可用依据完成本轮处理…'
    if stage:
        return {'stage': stage, 'message': message, 'run_id': event['run_id']}


def stream_message(service, session_id, request, *, heartbeat_seconds=10):
    """Disconnect detaches UI only; the claimed request finishes and is cached.

    A bounded queue drops only intermediate progress under backpressure. The
    terminal result is retained; reply deltas are produced from that result.
    """
    mailbox = Queue(maxsize=32)
    detached = Event()

    def put(kind, data):
        if detached.is_set():
            return
        try:
            mailbox.put_nowait((kind, data))
        except Full:
            if kind != 'status':
                try:
                    mailbox.get_nowait()
                except Empty:
                    pass
                mailbox.put_nowait((kind, data))

    def execute():
        def progress(event):
            projected = public_progress(event)
            if projected:
                put('status', projected)
        try:
            with observe_progress(service.store, progress):
                result = ConversationService(service).message(session_id, request)
            put('result', result)
        except PermissionError:
            put('error', {'code': 'access_denied', 'message': '无法访问这个会话或关联任务。'})
        except ValueError:
            put('error', {'code': 'request_conflict', 'message': '消息编号冲突，请检查后重试。'})
        except Exception:
            # Never copy raw exceptions (including provider responses) to SSE.
            put('error', {'code': 'processing_failed', 'message': '本轮处理未完成，请查看会话记录后重试。'})

    # Send the first frame before spending any time in a model or tool call.
    yield encode_sse('status', {'stage': 'received', 'message': '已收到，正在处理…',
                              'session_id': session_id, 'message_id': request.message_id})
    Thread(target=execute, name='rec-agent-message-stream', daemon=True).start()
    previous = None
    try:
        while True:
            try:
                kind, data = mailbox.get(timeout=heartbeat_seconds)
            except Empty:
                yield ': keep-alive\n\n'
                continue
            if kind == 'result':
                # Do not stream internal planning or unvalidated recommendation
                # drafts. The original message handler has committed this reply.
                text = data.get('reply', '')
                for index in range(0, len(text), 12):
                    yield encode_sse('reply_delta', {'text': text[index:index + 12]})
                yield encode_sse('result', data)
                return
            if kind == 'error':
                yield encode_sse(kind, data)
                return
            identity = (data.get('stage'), data.get('run_id'))
            if identity != previous:
                yield encode_sse(kind, data)
                previous = identity
    finally:
        detached.set()
