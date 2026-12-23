"""Four-arm virtual-clock evaluation, exported JSON/Markdown/standalone SVG."""
import argparse
import json
import math
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from .user_simulator import UserSimulator
except ImportError:
    from user_simulator import UserSimulator
from rec_agent.behavior import BehaviorService, UserEvent
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.engine import RecommendationEngine
from rec_agent.memory import MemoryPolicy
from rec_agent.models import Scene
from rec_agent.profile import ProfileService
from rec_agent.snapshot import SnapshotBuilder
from rec_agent.store import Store
from rec_agent.timeutil import to_utc_iso

ARMS = {'A':'原始基线', 'B':'仅显式偏好', 'C':'显式+行为学习', 'D':'显式+学习+衰减+多样性'}


def ratio(a,b):return a/b if b else None


def run_case(case, arm, days, seed, directory):
    catalog=Catalog()
    uid='u_newcomer';tid='t_demo'
    user=catalog.get_user(uid)
    user.hard.budget_max=55
    user.hard.dietary_forbid=['花生']
    settings=Settings(use_mock_llm=True, enable_personalization=arm in ('C','D'),
                      enable_preference_decay=arm=='D',enable_learned_diversity=arm=='D')
    store=Store(Path(directory)/f'{case["id"]}-{arm}-{days}.db')
    now=[datetime(2026,8,3,4,tzinfo=timezone.utc)]
    behavior=BehaviorService(catalog,store,settings,lambda:now[0]);profile=ProfileService(behavior)
    if arm!='A':
        MemoryPolicy(store).propose(uid,tid,{'memory_type':'preference','source':'user_explicit',
            'content':{'key':'long_term_categories','value':[case['category']]}},trusted=True)
    # Same frozen catalog and hard constraints for all groups; oracle evaluates facts, never model scores.
    eligible=[m for m in catalog.all_merchants() if m.is_open and m.status=='online' and
        any(p.in_stock and p.price<=55 and '花生' not in p.dietary_tags for p in m.products) and
        '花生' not in m.tags and abs(m.lng-121.47)<.025 and abs(m.lat-31.23)<.025]
    simulator=UserSimulator(case,seed,days);engine=RecommendationEngine(catalog,settings)
    rows=[];previous=set();all_shown=Counter();corrections=[];deletions=[]
    for day in range(days):
        now[0]=datetime(2026,8,3,4,tzinfo=timezone.utc)+timedelta(days=day)
        started=time.perf_counter()
        snapshot=SnapshotBuilder(catalog,store,settings).build(uid,now=now[0]);snapshot.user_initiated=True
        scene=Scene(scene_id=f'{day}',trigger='refresh',occurred_at=to_utc_iso(now[0]),location={'lng':121.47,'lat':31.23})
        output=engine.run(snapshot,scene)
        ranked=output.baseline[:3];ids=[m.merchant_id for m in ranked]
        latency=(time.perf_counter()-started)*1000
        truth=sorted(eligible,key=lambda m:simulator.utility(m,day,now[0]),reverse=True)
        ideal_id=truth[0].merchant_id if truth else None
        relevance=lambda m:max(0,min(3,simulator.utility(m,day,now[0])))
        dcg=sum((2**relevance(catalog.get_merchant(m.merchant_id))-1)/math.log2(i+2) for i,m in enumerate(ranked))
        idcg=sum((2**relevance(m)-1)/math.log2(i+2) for i,m in enumerate(truth[:3]))
        novel=sum(mid not in simulator.history for mid in ids)
        chosen=simulator.choose([catalog.get_merchant(mid) for mid in ids],day,now[0])
        violations=sum(any(p.price>55 or '花生' in p.dietary_tags for p in c.products) or '花生' in c.tags for c in ranked)
        active=[p for p in profile.rebuild(uid,tid) if p['dimension']=='category' and not p['context_scope'] and p['status']=='active' and p['score']>0]
        correct=sum(p['value']==simulator.target(day,now[0]) for p in active)
        rows.append(dict(day=day,hit=int(ideal_id in ids),ndcg=dcg/idcg if idcg else 0,choice=int(chosen is not None),
            diversity=len({c.category for c in ranked})/len(ranked) if ranked else 0,
            repeat=len(set(ids)&previous),shown=len(ids),novel=novel,learned=len(active),correct=correct,
            violations=violations,latency_ms=latency,target_hit=int(any(c.category==simulator.target(day,now[0]) for c in ranked))))
        for mid in ids:all_shown[mid]+=1
        previous=set(ids)
        # No future events: recommend at t, observe the user's action afterwards, learn for t+1.
        if arm in ('C','D'):
            if chosen:
                p=next(p for p in chosen.products if p.in_stock and p.price<=55 and '花生' not in p.dietary_tags)
                behavior.record(UserEvent(user_id=uid,event_type='consume',merchant_id=chosen.merchant_id,
                    product_id=p.product_id,event_time=to_utc_iso(now[0]),metadata={'confirmed':True,'amount':p.price},
                    idempotency_key=f'consume:{day}',source='simulator'))
            if case.get('correct') and day in (days//3,days//2):
                candidates=[p for p in profile.rebuild(uid,tid) if p['dimension']=='category' and not p['context_scope']]
                if candidates:
                    p=candidates[0];action='reject' if day==days//3 else 'delete'
                    profile.act(uid,tid,p['preference_id'],action)
                    (corrections if action=='reject' else deletions).append(p['preference_id'])
        shown_prefs={p['preference_id'] for p in profile.get(uid,tid)['preferences']}
        rows[-1].update(correction_ok=sum(pid not in shown_prefs for pid in corrections),correction_n=len(corrections),
                        deletion_restored=sum(pid in shown_prefs for pid in deletions),deletion_n=len(deletions))
    adaptation=None
    if case.get('later_category'):
        for day in range(math.ceil(days*.65),days-2):
            if all(rows[d]['target_hit'] for d in range(day,day+3)):
                adaptation=day-math.ceil(days*.65);break
    return {'case':case['id'],'name':case['name'],'arm':arm,'days':days,'rows':rows,'adaptation_days':adaptation,
        'metrics':summarize(rows),'failures':[{'day':r['day'],'reason':'Top-K 未包含独立效用模型的最优商家'} for r in rows if not r['hit']][:4]}


def summarize(rows):
    total=lambda k:sum(r[k] for r in rows)
    n=len(rows)
    return {'top_k_hit_rate':ratio(total('hit'),n),'ndcg_at_k':ratio(total('ndcg'),n),
        'choice_rate':ratio(total('choice'),n),'diversity':ratio(total('diversity'),n),
        'repeat_recommendation_rate':ratio(total('repeat'),total('shown')),'novelty':ratio(total('novel'),total('shown')),
        'preference_accuracy':ratio(total('correct'),total('learned')),
        'false_preference_rate':ratio(total('learned')-total('correct'),total('learned')),
        'hard_constraint_violation_rate':ratio(total('violations'),total('shown')),
        'correction_effectiveness':ratio(total('correction_ok'),total('correction_n')),
        'deleted_preference_restore_rate':ratio(total('deletion_restored'),total('deletion_n')),
        'cold_start_hit_rate':sum(r['hit'] for r in rows if r['day']<3)/sum(r['day']<3 for r in rows),
        'average_decision_ms':ratio(total('latency_ms'),n),
        'denominators':{'decisions':n,'recommendations':total('shown'),'inferred_category_snapshots':total('learned'),
            'correction_checks':total('correction_n'),'deletion_checks':total('deletion_n')}}


def export(results,out,seed):
    out.mkdir(parents=True,exist_ok=True)
    aggregates=[]
    for days in sorted({r['days'] for r in results}):
        for arm in ARMS:
            runs=[r for r in results if r['days']==days and r['arm']==arm]
            metrics=summarize([row for r in runs for row in r['rows']])
            measured=[r['adaptation_days'] for r in runs if r['adaptation_days'] is not None]
            metrics['interest_adaptation_days']=statistics.mean(measured) if measured else None
            metrics['adaptation_measured_cases']=len(measured)
            aggregates.append({'days':days,'arm':arm,**metrics})
    payload={'seed':seed,'k':3,'arms':ARMS,'aggregates':aggregates,'runs':results,
             'limitations':['合成用户不证明线上业务收益','置信度不是校准概率','耗时不包括LLM、HTTP和网络',
                 'A/B不收集学习画像，学习质量指标不适用','分组推荐导致后续行为不同，公共噪声与候选保持一致']}
    (out/'results.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')
    fmt=lambda v:'N/A' if v is None else f'{v:.4f}'
    lines=['# 长周期模拟评测报告','',f'固定随机种子 {seed}；K=3；9种独立效用用户；虚拟时钟。',
        '','本报告由实际运行生成，不代表真实线上业务收益。','',
        '|天数|实验组|命中率|NDCG@3|选择率|多样性|重复率|新鲜感|偏好准确率|错误偏好率|硬约束违反率|纠正生效率|删除后恢复率|适应天数|冷启动命中|平均毫秒|',
        '|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    keys=['top_k_hit_rate','ndcg_at_k','choice_rate','diversity','repeat_recommendation_rate','novelty',
          'preference_accuracy','false_preference_rate','hard_constraint_violation_rate','correction_effectiveness',
          'deleted_preference_restore_rate','interest_adaptation_days','cold_start_hit_rate','average_decision_ms']
    for r in aggregates:lines.append('|'+str(r['days'])+'|'+r['arm']+' '+ARMS[r['arm']]+'|'+'|'.join(fmt(r[k]) for k in keys)+'|')
    lines+=['','## 结果与失败分析','']
    for days in sorted({r['days'] for r in results}):
        group={r['arm']:r for r in aggregates if r['days']==days}
        delta=group['D']['top_k_hit_rate']-group['A']['top_k_hit_rate']
        lines.append(f'- {days}天：D相对A命中率差 {delta:+.4f}。固定明确偏好优先于行为推断，兴趣改变时可能滞后；多样性也可能挤出高效用重复商家。')
    for r in results:
        if r['arm']=='D' and r['failures']:
            lines.append(f'- {r["days"]}天 / {r["name"]} / D：'+str(r['failures']))
    lines+=['','![每日命中率趋势](trends.svg)','','完整逐日记录、分母和各用户失败样本见 results.json。',
        '','指标口径见 ../../../docs/长周期模拟评测.md。空分母返回 null/N/A。适应时间无满足连续3天命中时返回 N/A；不作为成功。']
    (out/'report.md').write_text('\n'.join(lines),encoding='utf-8')
    colors=['#607d8b','#bf843c','#599773','#24684f'];w=900;h=280
    svg=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}"><rect width="900" height="280" fill="#f7f8f4"/><text x="30" y="25" font-family="sans-serif">Daily Top-3 hit rate / longest horizon</text>']
    days=max(r['days'] for r in results)
    for index,arm in enumerate(ARMS):
        values=[statistics.mean(r['rows'][d]['hit'] for r in results if r['arm']==arm and r['days']==days) for d in range(days)]
        points=' '.join(f'{40+d/max(1,days-1)*800:.1f},{230-v*180:.1f}' for d,v in enumerate(values))
        svg.append(f'<polyline points="{points}" fill="none" stroke="{colors[index]}" stroke-width="2"/><text x="{40+index*200}" y="265" fill="{colors[index]}" font-family="sans-serif">Arm {arm}</text>')
    svg.append('</svg>');(out/'trends.svg').write_text(''.join(svg),encoding='utf-8')
    return aggregates


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--days',type=int,nargs='+',default=[7,30,90]);parser.add_argument('--seed',type=int,default=20261223)
    parser.add_argument('--output',type=Path,default=Path(__file__).with_name('reports')/'long_term')
    args=parser.parse_args()
    if any(d<3 or d>365 for d in args.days):parser.error('days must be 3..365')
    cases=json.loads(Path(__file__).with_name('long_term_cases.json').read_text(encoding='utf-8'));results=[]
    with tempfile.TemporaryDirectory() as directory:
        for days in args.days:
            for i,case in enumerate(cases):
                for arm in ARMS:results.append(run_case(case,arm,days,args.seed+i*10000,directory))
                print(f'{days} days: {case["id"]} complete',flush=True)
    export(results,args.output,args.seed)
    print('Report:',args.output/'report.md')


if __name__=='__main__':main()
