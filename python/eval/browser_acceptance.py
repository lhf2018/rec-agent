"""Real Chromium UI acceptance with an isolated database and saved screenshots.

Optional developer dependency: pip install playwright (uses installed Chrome).
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT.parent/'docs'/'images'/'phase3'
REPORT=ROOT/'eval'/'reports'/'browser_acceptance.json'
URL='http://127.0.0.1:8013'
UID='u_learning_demo'


def call(path,body=None,method=None):
    data=json.dumps(body).encode() if body is not None else None
    req=urllib.request.Request(URL+path,data=data,method=method,headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=30) as r:return json.load(r)


def start(db):
    env={**os.environ,'REC_AGENT_ACCEPTANCE_DB':str(db),'PYTHONIOENCODING':'utf-8'}
    proc=subprocess.Popen([sys.executable,'-m','uvicorn','eval.browser_server:app','--host','127.0.0.1','--port','8013'],
        cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    for _ in range(100):
        if proc.poll() is not None:raise RuntimeError('acceptance_server_failed')
        try:
            call('/health');return proc
        except Exception:time.sleep(.1)
    proc.terminate();raise RuntimeError('acceptance_server_timeout')


def main():
    OUT.mkdir(parents=True,exist_ok=True);REPORT.parent.mkdir(parents=True,exist_ok=True)
    checks=[];errors=[];screens=[]
    with tempfile.TemporaryDirectory() as directory:
        db=Path(directory)/'acceptance.db';server=start(db)
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(channel='chrome',headless=True)
                page=browser.new_page(viewport={'width':1440,'height':1000},device_scale_factor=1)
                page.on('pageerror',lambda error:errors.append(str(error)))
                def shot(name):
                    page.screenshot(path=str(OUT/(name+'.png')),full_page=True);screens.append(name+'.png')
                def send(text):
                    page.locator('#message').fill(text);page.locator('#send').click();expect(page.locator('#send')).to_be_enabled(timeout=30000)
                def tab(text):page.locator('#profile-center nav').get_by_role('button',name=text,exact=True).click()
                page.goto(URL);page.locator('#user').select_option(UID)
                send('今天想吃清淡的')
                card=page.locator('.recommendation').first
                expect(card).to_be_visible();card.get_by_role('button',name='就选这家',exact=True).click()
                expect(card.locator('.feedback-status')).to_contain_text('不代表真实下单')
                card.get_by_role('button',name='收藏',exact=True).click();expect(card.locator('.feedback-status')).to_contain_text('已收藏')
                card.get_by_role('button',name='吃过了',exact=True).click()
                modal=page.locator('dialog[open]').last
                modal.get_by_role('spinbutton',name='真实消费金额').fill('32')
                modal.get_by_role('button',name='确认吃过并记录').click()
                expect(card.locator('.feedback-status')).to_contain_text('真实消费')
                shot('01-recommendation-actions');checks.append('新用户SSE推荐、选择/收藏/确认消费区分')
                send('我对花生过敏')
                now=datetime.now(timezone.utc)
                for i,(mid,days,product,amount) in enumerate([
                    *[('m_spicy_1',d,'p_spicy_pot',45) for d in (20,18,16,14)],
                    *[('m_salad_1',d,'p_salad_chicken',36) for d in (6,5,4,3,2,1)]]):
                    # Product identifiers are discovered from fixture facts below.
                    catalog=json.loads((ROOT/'fixtures'/'catalog.json').read_text(encoding='utf-8'))
                    product=next(m['products'][0]['product_id'] for m in catalog['merchants'] if m['merchant_id']==mid)
                    call('/v1/user-events',{'user_id':UID,'event_type':'consume','merchant_id':mid,'product_id':product,
                        'event_time':(now-timedelta(days=days)).isoformat(),'metadata':{'confirmed':True,'amount':amount},
                        'idempotency_key':'browser-history:'+str(i)})
                page.locator('#open-profile').click();expect(page.locator('#profile-center')).to_be_visible()
                expect(page.locator('#profile-center')).to_contain_text('根据行为推测');shot('02-profile-center')
                page.locator('#profile-center .profile-card[data-scope="global"]').filter(has_text='喜欢的品类 · 轻食').get_by_role('button',name='查看依据').click()
                evidence=page.locator('dialog[open]').last;expect(evidence).to_contain_text('独立证据');shot('03-preference-evidence');evidence.get_by_role('button',name='关闭',exact=True).click()
                expect(page.locator('#profile-center nav button')).to_have_count(3)
                tab('选择与消费记录');expect(page.locator('#profile-center')).to_contain_text('已确认消费');shot('04-behavior-history')
                tab('口味与忌口');page.get_by_text('最近口味有什么变化',exact=True).click();expect(page.locator('#profile-center .profile-changes')).to_contain_text('此前23天');shot('05-interest-changes');checks.append('三个入口、真实证据、消费记录和页内口味变化')
                row=page.locator('#profile-center .profile-card[data-scope="global"]').filter(has_text='喜欢的品类 · 轻食');row.get_by_role('button',name='否定',exact=True).click()
                expect(page.locator('#profile-center')).to_contain_text('已否定');expect(page.locator('#profile-center .profile-card').filter(has_text='喜欢的品类 · 轻食')).to_have_count(0)
                shot('06-user-correction')
                call(f'/v1/users/{UID}/profile/rebuild',{})
                page.reload();page.locator('#user').select_option(UID);page.locator('#open-profile').click()
                expect(page.locator('#profile-center .profile-card').filter(has_text='喜欢的品类 · 轻食')).to_have_count(0)
                # Persisted suppression is also checked across an actual server restart.
                server.terminate();server.wait(timeout=10);server=start(db)
                profile=call(f'/v1/users/{UID}/profile')
                assert not any(x['dimension']=='category' and x['value']=='轻食' for x in profile['preferences'])
                checks.append('否定推断后，刷新、全量重建和服务重启均不恢复')
                page.locator('#profile-center .profile-header').get_by_role('button',name='关闭',exact=True).click()
                send('推荐一家符合我口味但最近没吃过的餐厅')
                history=call(f'/v1/users/{UID}/sessions')['sessions'];sid=history[0]['session_id']
                msg=call(f'/v1/sessions/{sid}/messages?user_id={UID}')['messages']
                rec=next(m['response']['recommendation'] for m in reversed(msg) if m['response'] and m['response'].get('recommendation'))
                assert rec['metrics']['personalization_applied']
                catalog=json.loads((ROOT/'fixtures'/'catalog.json').read_text(encoding='utf-8'))
                product_facts={p['product_id']:p for m in catalog['merchants'] for p in m['products']}
                assert all('花生' not in product_facts[p['product_id']].get('dietary_tags',[]) for m in rec['merchants'] for p in m['products'])
                personalized=[m for m in rec['merchants'] if m['score_details']]
                assert personalized
                cards=page.locator('.recommendation');cards.last.get_by_role('button',name='为什么推荐',exact=True).click()
                expect(page.locator('dialog[open]').last).to_contain_text('最终得分');shot('07-personalized-explanation');page.locator('dialog[open]').last.get_by_role('button',name='关闭',exact=True).click()
                checks.append('个性化真实参与主链路排序，页面展示分项与依据')
                page.locator('#open-profile').click();tab('学习设置')
                page.get_by_role('checkbox',name='从我的选择中学习口味').uncheck();expect(page.locator('#profile-center')).to_contain_text('下一次请求立即生效')
                before=call(f'/v1/users/{UID}/profile')['preferences']
                result=call('/v1/user-events',{'user_id':UID,'event_type':'select','merchant_id':'m_burger_hot','idempotency_key':'after-off'})
                assert result['event']['learnable'] is False
                assert call(f'/v1/users/{UID}/profile')['preferences']==before
                page.get_by_role('checkbox',name='用已学到的口味推荐').uncheck();shot('08-privacy-settings')
                page.locator('#profile-center .profile-header').get_by_role('button',name='关闭',exact=True).click()
                send('今天想吃面食')
                msgs=call(f'/v1/sessions/{sid}/messages?user_id={UID}')['messages']
                last=next(m['response']['recommendation'] for m in reversed(msgs) if m['response'] and m['response'].get('recommendation'))
                assert not last['metrics']['personalization_applied']
                checks.append('关闭学习后冻结画像；关闭个性化后回退原排序')
                send('以后别推辣的');expect(page.locator('#memories')).to_contain_text('辣')
                send('换一批');send('为什么推荐这家');checks.append('多轮、换批、明确约束、记忆和推荐解释回归')
                page.set_viewport_size({'width':390,'height':844});page.locator('#open-profile').click();tab('选择与消费记录');shot('09-mobile-history')
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                expect(page.locator('#profile-center')).to_be_visible();checks.append('390px移动端无水平溢出且画像足迹可操作')
                assert not errors,errors
                browser.close()
        finally:
            server.terminate();server.wait(timeout=10)
    REPORT.write_text(json.dumps({'passed':True,'checks':checks,'screenshots':screens,'console_errors':errors},ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'passed':True,'checks':checks,'screenshots':len(screens)},ensure_ascii=False))


if __name__=='__main__':main()
