"""Backward-compatible feedback facade over the unified event ledger."""
from datetime import timedelta
from rec_agent.behavior import BehaviorService, UserEvent
from rec_agent.config import get_settings
from rec_agent.models import FeedbackRequest
from rec_agent.timeutil import to_utc_iso, utc_now


class FeedbackService:
    def __init__(self, catalog, store, settings=None):
        self.catalog, self.store = catalog, store
        self.settings = settings or get_settings()

    def apply(self, task_id: str, body: FeedbackRequest) -> dict:
        task = self.store.get_task(task_id)
        if not task:
            return {'ok': False, 'error': 'task_not_found'}
        owner = task.get('request', {})
        uid, tid = owner.get('user_id'), owner.get('tenant_id', 't_demo')
        if (body.user_id and body.user_id != uid) or (body.tenant_id and body.tenant_id != tid):
            return {'ok': False, 'error': 'task_owner_mismatch'}
        if not uid:
            return {'ok': False, 'error': 'user_missing'}
        try:
            with self.store._conn():
                result = BehaviorService(self.catalog, self.store, self.settings).record(UserEvent(
                    user_id=uid, tenant_id=tid, task_id=task_id, event_type=body.event_type,
                    merchant_id=body.merchant_id, product_id=body.product_id, event_time=body.event_time,
                    idempotency_key=body.idempotency_key or f'{task_id}:{body.merchant_id}:{body.event_type}:{body.event_time or "once"}',
                    context=body.context, metadata=body.metadata, learn=body.learn, source='feedback'))
                if result['duplicate']:
                    return result
                e = result['event']
                self.store.add_feedback(task_id, uid, e['merchant_id'], body.event_type, e['event_time'])
                if body.event_type in ('impression', 'click', 'not_interested'):
                    self.store.record_exposure(uid, e['merchant_id'], body.event_type, event_time=e['event_time'], task_id=task_id)
                from rec_agent.memory import MemoryPolicy
                labels = {'click':'查看商家','select':'选择商家','favorite':'收藏商家','consume':'确认消费',
                          'order':'手动确认下单','not_interested':'不感兴趣','undo':'撤销反馈'}
                if body.event_type != 'impression':
                    MemoryPolicy(self.store).propose(uid, tid, {
                    'memory_type': 'episodic', 'content': {'key': 'event', 'value': labels.get(body.event_type, '反馈') + '：' + (e.get('facts', {}).get('merchant_name') or str(e['merchant_id']))},
                    'source': 'feedback', 'evidence_ref': e['event_id'],
                    'expires_at': to_utc_iso(utc_now() + timedelta(days=self.settings.not_interested_ttl_days)) if body.event_type == 'not_interested' else None,
                    }, trusted=True)
                return result
        except (ValueError, PermissionError) as exc:
            return {'ok': False, 'error': str(exc)}
