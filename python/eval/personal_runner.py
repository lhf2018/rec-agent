"""Replay initial memories -> messages/feedback -> recommendations without API keys."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.memory import MemoryPolicy
from rec_agent.models import FeedbackRequest, MessageRequest
from rec_agent.service import RecommendationService
from rec_agent.store import Store


def run():
    cases = json.loads(Path(__file__).with_name('personal_cases.json').read_text(encoding='utf-8'))
    rows = []
    for case in cases:
        with tempfile.TemporaryDirectory() as directory:
            svc = RecommendationService(Catalog(), Store(Path(directory) / 'eval.db'), Settings(use_mock_llm=True))
            policy = MemoryPolicy(svc.store)
            uid, tid = 'u_noodle_regular', 't_demo'
            for memory in case['initial']:
                assert policy.propose(uid, tid, memory, trusted=True)['ok']
            recommendations = []
            first_run = None
            for index, message in enumerate(case['messages']):
                req = MessageRequest(tenant_id=tid, user_id=uid, message=message, message_id=f'm{index}', scene={
                    'scene_id': 'eval', 'trigger': 'refresh', 'occurred_at': '2026-12-22T12:00:00Z',
                    'location': {'lng': 121.47, 'lat': 31.23}})
                reply = ConversationService(svc).message('eval', req)
                if case.get('awaiting'):
                    if index == 0:
                        assert reply['state'] == 'awaiting_user'
                        first_run = reply['run_id']
                        svc = RecommendationService(Catalog(), Store(svc.store.path), svc.settings)
                    else:
                        assert reply['run_id'] == first_run and reply['state'] == 'completed'
                rec = reply.get('recommendation')
                if rec:
                    for m in rec['merchants']:
                        merchant = svc.catalog.get_merchant(m['merchant_id'])
                        assert case.get('forbid') not in merchant.tags
                        assert all(case.get('forbid') not in p.dietary_tags for p in merchant.products
                                   if p.product_id in {x['product_id'] for x in m['products']})
                    if recommendations:
                        assert not ({m['merchant_id'] for m in rec['merchants']} &
                                    {m['merchant_id'] for m in recommendations[-1]['merchants']})
                    recommendations.append(rec)
                if '为什么' in message:
                    event = next(e for e in svc.store.run_events(reply['run_id']) if e['kind'] == 'explanation')
                    assert event['evidence_ids'] and all(e in reply['reply'] for e in event['evidence_ids'])
            assert recommendations and recommendations[0]['merchants']
            if case.get('feedback'):
                rec = recommendations[-1]
                assert svc.feedback(rec['task_id'], FeedbackRequest(event_type=case['feedback'],
                    merchant_id=rec['merchants'][0]['merchant_id']))['ok']
            active = svc.store.list_memories(uid)
            if case.get('memory_type'):
                assert active and all(m['memory_type'] == case['memory_type'] for m in active)
            if case.get('superseded'):
                assert len(svc.store.list_memories(uid, status='superseded')) == case['superseded']
            rows.append({'case': case['name'], 'passed': True, 'recommendations': len(recommendations), 'active_memories': len(active)})
    return {'passed': len(rows), 'total': len(cases), 'rows': rows}


if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, indent=2))
