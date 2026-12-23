"""Exercise the real scheduler and lunch-plan UI in an isolated service/database.

The test alone brings future slots forward in its temporary DB; production has
no manual trigger endpoint. Requires Playwright and installed Chrome.
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT.parent/'docs'/'images'/'plans'
REPORT = ROOT/'eval'/'reports'/'plan_browser_acceptance.json'
UID = 'u_newcomer'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    errors, checks = [], []

    def call(path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url+path, data=data, headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.load(response)

    def start(db):
        env = {**os.environ, 'REC_AGENT_ACCEPTANCE_DB':str(db), 'PYTHONIOENCODING':'utf-8',
               'REC_AGENT_PLAN_POLL_SECONDS':'1', 'REC_AGENT_DND_START_HOUR':'0', 'REC_AGENT_DND_END_HOUR':'0',
               'REC_AGENT_FORCE_ROUTE':'RULE_ENGINE'}
        proc = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'eval.browser_server:app', '--host','127.0.0.1','--port',str(port)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError('isolated_server_failed')
                try:
                    call('/health')
                    return proc
                except OSError:
                    time.sleep(.1)
            raise RuntimeError('isolated_server_timeout')
        except BaseException:
            proc.terminate()
            proc.wait(timeout=10)
            raise

    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory)/'plans.db'
        server = start(db)
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel='chrome', headless=True)
                page = browser.new_page(viewport={'width':1440,'height':1000}, device_scale_factor=1)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(url)
                page.locator('#user').select_option(UID)
                page.locator('#open-plans').click()
                dialog = page.locator('#plan-center')
                expect(dialog).to_be_visible()
                dialog.locator('[name=days]').fill('2')
                dialog.get_by_role('button', name='创建午餐计划', exact=True).click()
                expect(dialog).to_contain_text('计划已创建')
                card = dialog.locator('.plan-card').first
                expect(card).to_contain_text('2 个工作日')
                page.screenshot(path=str(OUT/'01-created.png'), full_page=True)
                card.get_by_role('button', name='暂停', exact=True).click()
                expect(card).to_contain_text('已暂停')
                card.get_by_role('button', name='恢复', exact=True).click()
                expect(card).to_contain_text('进行中')
                checks.append('表单创建、暂停、恢复')
                plan = call(f'/v1/users/{UID}/plans')['plans'][0]
                slot = plan['occurrences'][0]
                now = datetime.now(timezone.utc)
                with sqlite3.connect(db) as c:
                    c.execute('UPDATE plan_occurrences SET due_at=?,expires_at=? WHERE occurrence_id=?',
                              ((now-timedelta(seconds=2)).isoformat().replace('+00:00','Z'),
                               (now+timedelta(minutes=30)).isoformat().replace('+00:00','Z'), slot['occurrence_id']))
                c.close()
                for _ in range(100):
                    result = call(f"/v1/users/{UID}/plans/{plan['plan_id']}")
                    if result['occurrences'][0]['state'] == 'delivered':
                        break
                    time.sleep(.1)
                assert result['occurrences'][0]['state'] == 'delivered', result
                dialog.get_by_role('button', name='刷新计划', exact=True).click()
                expect(card).to_contain_text('已生成 1 次推荐')
                card.locator('.plan-slot').first.locator('summary').click()
                rec = card.locator('.recommendation').first
                expect(rec).to_be_visible()
                rec.get_by_role('button', name='就选这家', exact=True).click()
                expect(rec.locator('.feedback-status')).to_contain_text('不代表真实下单')
                rec.get_by_role('button', name='吃过了', exact=True).click()
                consumption = page.locator('dialog[open]').last
                consumption.get_by_role('spinbutton', name='真实消费金额').fill('28')
                consumption.get_by_role('button', name='确认吃过并记录').click()
                expect(rec.locator('.feedback-status')).to_contain_text('真实消费')
                dialog.get_by_role('button', name='刷新计划', exact=True).click()
                expect(card).to_contain_text('已确认消费 1 次，共 28 元')
                card.locator('.plan-slot').first.locator('summary').click()
                page.screenshot(path=str(OUT/'02-delivered.png'), full_page=True)
                checks.append('后台实际唤醒、Guard推荐、选择与确认消费区分、证据回顾')
                server.terminate()
                server.wait(timeout=10)
                server = start(db)
                page.reload()
                page.locator('#user').select_option(UID)
                page.locator('#open-plans').click()
                expect(card).to_contain_text('已确认消费 1 次，共 28 元')
                assert call(f"/v1/users/{UID}/plans/{plan['plan_id']}")['progress']['delivered'] == 1
                checks.append('真实服务重启后计划、结果与消费证据保留')
                card.get_by_role('button', name='取消计划', exact=True).click()
                expect(card).to_contain_text('已取消')
                expect(card).to_contain_text('已确认消费 1 次，共 28 元')
                dialog.locator('.profile-header').get_by_role('button', name='关闭', exact=True).click()
                page.locator('#message').fill('未来5个工作日，午餐每次不超过30元，11:30给我建议，不要连续两天同品类')
                page.locator('#send').click()
                expect(page.locator('#send')).to_be_enabled(timeout=30000)
                expect(page.locator('#messages')).to_contain_text('已创建 5 个工作日的午餐计划')
                checks.append('SSE自然语言创建和取消保留历史')
                page.set_viewport_size({'width':390,'height':844})
                page.locator('#open-plans').click()
                expect(dialog).to_be_visible()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert dialog.evaluate('(el)=>el.scrollWidth <= el.clientWidth')
                page.screenshot(path=str(OUT/'03-mobile.png'), full_page=True)
                checks.append('390px移动页面与计划弹窗无横向溢出')
                browser.close()
            assert not errors, errors
            REPORT.write_text(json.dumps({'checks':checks,'page_errors':errors,'screenshots':[str(p.relative_to(ROOT.parent)) for p in OUT.glob('*.png')]}, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps({'checks':checks,'page_errors':errors},ensure_ascii=False))
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == '__main__':
    main()
