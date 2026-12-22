"""Offline behavioural quality corpus through the real service chain, no API key."""
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.models import MessageRequest, Scene
from rec_agent.service import RecommendationService
from rec_agent.store import Store


def run():
    cases = json.loads(Path(__file__).with_name('quality_cases.json').read_text(encoding='utf-8'))
    rows, latencies, model_calls, tools, tokens, degraded = [], [], 0, 0, 0, 0
    scene = {'scene_id':'quality', 'trigger':'refresh', 'occurred_at':'2026-12-22T04:00:00Z',
             'location':{'lng':121.47,'lat':31.23}}
    for case in cases:
        errors=[]
        with tempfile.TemporaryDirectory() as directory:
            svc=RecommendationService(Catalog(), Store(Path(directory)/'quality.db'), Settings(use_mock_llm=True))
            results=[]
            for i, message in enumerate(case['messages']):
                began=time.perf_counter()
                result=ConversationService(svc).message('quality', MessageRequest(tenant_id='t_demo', user_id='u_newcomer',
                    message=message, message_id=f'message-{i}', scene=scene))
                results.append(result)
                metric=result['metrics']; model_calls+=metric['model_calls']; tools+=metric['tool_calls']; tokens+=metric['total_tokens']
                latencies.append(round((time.perf_counter()-began)*1000,2)); degraded += result['state']=='degraded' or (result.get('recommendation') or {}).get('status')=='degraded'
                rec=result.get('recommendation')
                if rec:
                    for merchant in rec['merchants']:
                        item=svc.catalog.get_merchant(merchant['merchant_id'])
                        forbid=case.get('forbid')
                        if forbid and (forbid in item.tags or any(forbid in p.dietary_tags for p in item.products
                            if p.product_id in {p2['product_id'] for p2 in merchant['products']})):
                            errors.append('hard_constraint_violation')
                        if i==len(case['messages'])-1 and case.get('last_budget') and item.avg_price>case['last_budget']:
                            errors.append('budget_violation')
                if '为什么' in message:
                    event=next((e for e in svc.store.run_events(result['run_id']) if e['kind']=='explanation'),None)
                    if not event or not event['evidence_ids'] or not all(e in result['reply'] for e in event['evidence_ids']):
                        errors.append('unverifiable_explanation')
            if case.get('min_results') and len((results[-1].get('recommendation') or {}).get('merchants',[])) < case['min_results'] and not any((r.get('recommendation') or {}).get('merchants') for r in results):
                errors.append('missing_recommendation')
            active=svc.store.list_memories('u_newcomer')
            if 'memory_count' in case and len(active)!=case['memory_count']: errors.append('unexpected_memory_write')
            if case.get('memory_key') and not any(m['content']['key']==case['memory_key'] for m in active): errors.append('missing_memory')
            if results[-1]['state']!=case.get('state','completed'): errors.append('unexpected_state')
            if case.get('same_run') and results[0]['run_id']!=results[-1]['run_id']: errors.append('clarification_not_resumed')
            if case.get('disjoint'):
                sets=[{m['merchant_id'] for m in r['recommendation']['merchants']} for r in results if r.get('recommendation')]
                if len(sets)!=2 or sets[0]&sets[1]: errors.append('refresh_repeated')
            if case.get('block_ordinal'):
                target=results[0]['recommendation']['merchants'][case['block_ordinal']-1]['merchant_id']
                if target in {m['merchant_id'] for m in results[-1]['recommendation']['merchants']}: errors.append('ordinal_not_blocked')
            snapshot=svc.snapshots.build('u_newcomer')
            if case.get('timing_at'):
                decision=svc.policy.check_eligibility(snapshot,Scene.model_validate({**scene,'occurred_at':case['timing_at']}))
                if decision.reason_code!=case['timing_reason']:errors.append('timing_not_enforced')
            if case.get('timing_cap') and snapshot.delivery_preferences['max_per_day']!=case['timing_cap']:errors.append('timing_cap_not_saved')
            rows.append({'case':case['name'],'passed':not errors,'errors':errors,'turns':len(results)})
    samples=sorted(latencies)
    return {'passed':sum(r['passed'] for r in rows),'total':len(rows),'mode':'mock',
            'metrics':{'turns':len(samples),'model_calls':model_calls,'tool_calls':tools,'total_tokens':tokens,
                       'fallback_rate':round(degraded/max(1,len(samples)),4),
                       'latency_p50_ms':round(statistics.median(samples),2),
                       'latency_p95_ms':samples[min(len(samples)-1, int((len(samples)-1)*.95))],
                       'latency_scope':'end_to_end_message_with_recommendation',
                       'model_call_scope':'conversation_planner; recommendation calls are in nested metrics',
                       'cost_note':'Mock tokens and paid cost are zero; live price is not estimated.'},'rows':rows}


if __name__=='__main__':
    report=run()
    print(json.dumps(report,ensure_ascii=False,indent=2))
    raise SystemExit(0 if report['passed']==report['total'] else 1)
