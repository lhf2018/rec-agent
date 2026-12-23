"""Deterministic natural-language authorization and rendering for profile tools."""
from datetime import timedelta

from rec_agent.timeutil import to_utc_iso

READ_TOOLS = {'get_user_profile', 'get_behavior_history', 'get_preference_evidence',
              'get_interest_changes', 'get_consumption_summary'}
WRITE_TOOLS = {'confirm_preference', 'reject_preference', 'correct_preference', 'record_feedback', 'set_learning_privacy'}
PROFILE_TOOLS = READ_TOOLS | WRITE_TOOLS


def plan_profile(service, uid, tid, message, task=None):
    if any(word in message for word in ('改成', '改为')):
        import re
        parts = re.split('改成|改为', message, maxsplit=1)
        prefs = service.profiles.rebuild(uid, tid)
        old = next((p for p in prefs if p['value'] in parts[0] and not p['context_scope']), None)
        if old:
            merchants = service.catalog.all_merchants()
            values = ({m.category for m in merchants} if old['dimension'] == 'category' else
                      {t for m in merchants for t in m.tags} if old['dimension'] == 'taste' else set())
            targets = [v for v in values if v in parts[1]]
            if len(targets) == 1:
                return 'correct_preference', {'preference_id': old['preference_id'], 'value': targets[0]}
    if any(x in message for x in ('不要再根据我的消费记录学习', '关闭行为学习', '不要根据我的消费记录学习')):
        return 'set_learning_privacy', {'learning_enabled': False}
    if any(x in message for x in ('以后不要根据我的历史消费进行推荐', '关闭个性化推荐')):
        return 'set_learning_privacy', {'personalization_enabled': False}
    if any(x in message for x in ('不要根据这次选择学习', '不要记住这个偏好', '只是偶尔吃一次')):
        events = service.behavior.events(uid, tid, active_only=True)
        choices = [e for e in events if e['event_type'] in ('select', 'favorite', 'consume', 'order')
                   and (not task or e['task_id'] == task['task_id'])]
        if choices:
            return 'record_feedback', {'target_event_id': choices[-1]['event_id']}
        return 'get_user_profile', {}
    if any(x in message for x in ('你觉得我喜欢', '我的画像', '了解我', '喜欢吃什么')):
        return 'get_user_profile', {}
    if '变化' in message and any(x in message for x in ('习惯', '消费', '兴趣')):
        return 'get_interest_changes', {}
    if any(x in message for x in ('花多少钱', '吃了几次', '消费汇总')):
        args = {}
        if '上周' in message:
            now = service.behavior.clock()
            start = (now + timedelta(minutes=service.settings.learning_utc_offset_minutes)).replace(hour=0, minute=0, second=0, microsecond=0)
            start -= timedelta(days=start.weekday() + 7, minutes=service.settings.learning_utc_offset_minutes)
            args.update(start=to_utc_iso(start), end=to_utc_iso(start + timedelta(days=7, microseconds=-1)))
        if '面' in message:
            args['category'] = '面食'
        return 'get_consumption_summary', args
    if '最近经常吃' in message:
        return 'get_behavior_history', {}
    if any(x in message for x in ('为什么觉得', '不喜欢', '删除你对我的', '确认这个偏好', '确认我喜欢', '确认偏好')):
        prefs = service.profiles.rebuild(uid, tid)
        matches = [p for p in prefs if p['value'] in message and not p['context_scope']]
        if matches:
            p = matches[0]
            if '为什么' in message:
                return 'get_preference_evidence', {'preference_id': p['preference_id']}
            if '不喜欢' in message or '删除' in message:
                return 'reject_preference', {'preference_id': p['preference_id']}
            return 'confirm_preference', {'preference_id': p['preference_id']}
    return None


def execute_profile(gateway, name, args):
    service, uid, tid = gateway.service, gateway.user_id, gateway.tenant_id
    service.behavior.owner(uid, tid)
    if name in WRITE_TOOLS:
        task = None
        session = service.store.get_session(service.store.get_run(gateway.run_id)['session_id'], uid, tid)
        if session.get('task_id'):
            task = service.store.get_task(session['task_id'])
        planned = plan_profile(service, uid, tid, gateway.message, task)
        if planned != (name, args):
            return {'ok': False, 'reason': 'explicit_user_evidence_required'}
    if name == 'get_user_profile':
        return {'ok': True, 'profile': service.profiles.get(uid, tid)}
    if name == 'get_behavior_history':
        return {'ok': True, 'events': service.behavior.events(uid, tid, active_only=True, **args)[-50:]}
    if name == 'get_preference_evidence':
        return {'ok': True, **service.profiles.evidence(uid, tid, args['preference_id'])}
    if name == 'get_interest_changes':
        return {'ok': True, **service.profiles.changes(uid, tid)}
    if name == 'get_consumption_summary':
        return {'ok': True, **service.profiles.consumption(uid, tid, **args)}
    if name in ('confirm_preference', 'reject_preference', 'correct_preference'):
        return service.profiles.act(uid, tid, args['preference_id'], name.split('_')[0], args.get('value'))
    if name == 'set_learning_privacy':
        from rec_agent.behavior import LearningSettings
        body = service.behavior.settings_for(uid, tid).model_dump()
        body.update(args)
        return {'ok': True, 'settings': service.behavior.set_settings(uid, tid, LearningSettings(**body))}
    if name == 'record_feedback':
        from rec_agent.behavior import UserEvent
        # This narrow natural-language operation revokes the last learning evidence;
        # the LLM cannot invent orders, consumption, target ids, or timestamps.
        return service.behavior.record(UserEvent(user_id=uid, tenant_id=tid, event_type='correction',
            metadata=args, idempotency_key='ignore:' + gateway.evidence_ref))
    return {'ok': False, 'reason': 'unknown_profile_tool'}


def render_profile(name, result, service):
    if not result.get('ok'):
        return '该操作未执行：' + result.get('reason', '请查看记录')
    if 'profile' in result:
        return result['profile']['summary']
    if 'explanation' in result:
        return result['explanation']
    if name == 'get_consumption_summary':
        avg = result['lunch_average']
        return f"范围内共有{result['count']}次已确认消费，合计{result['total_amount']:.2f}元。" + (
            f"其中{result['lunch_count']}次午餐，平均{avg:.2f}元。" if avg is not None else '暂无足够的午餐金额记录。')
    if name == 'get_interest_changes':
        return result['message'] + ' '.join(f"{p['category']}：最近{p['recent_count']}/{p['recent_total']}，此前{p['prior_count']}/{p['prior_total']}。" for p in result['items'])
    if name == 'get_behavior_history':
        consumed = [e for e in result['events'] if e['event_type'] == 'consume']
        return '最近记录的已确认消费：' + ('、'.join(service.catalog.get_merchant(e['merchant_id']).name for e in consumed) if consumed else '暂无记录')
    return '已更新，后续请求立即遵守。你也可以在个人画像中心查看和管理。'
