"""Deterministic, evidence-bound language interpretation shared by Mock and live."""
import json
import re
from datetime import timedelta, timezone

from rec_agent.timeutil import utc_now, to_utc_iso

TOPICS = ('清淡', '面食', '沙拉', '汉堡', '咖啡')
NUMBERS = {'一': 1, '两': 2, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def number(text):
    return int(text) if text.isdigit() else NUMBERS.get(text)


def interpret(message, task=None, now=None):
    clock = now or utc_now()
    local = clock.astimezone(timezone(timedelta(hours=8)))
    expiry = to_utc_iso((local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
    out = {'intent': 'need', 'topic': '', 'budget_max': None, 'temporary_forbid': [],
           'proposals': [], 'question': None, 'expires_at': expiry}
    text = message.strip()
    permanent = any(w in text for w in ('以后', '记住', '一直', '再也', '忌口', '过敏', '长期'))
    temporary = any(w in text for w in ('今天', '这次', '现在', '暂时', '本次', '今晚', '中午')) and not permanent
    if any(w in text for w in ('为什么', '原因', '理由')):
        out['intent'] = 'explain'
    if any(w in text for w in ('换一批', '换一家', '换几家')):
        out['intent'] = 'refresh'
    if any(w in text for w in ('不是不', '并非不', '不一定', '如果', '除非', '不过敏', '没有过敏')):
        out.update(intent='clarify', question='这是仅限这次的需求，还是希望长期记住的偏好？请分开说明。')
        return out
    clauses = re.split(r'[，。；;\n]', text)
    for topic in TOPICS:
        if topic in text:
            if any(w + topic in text for w in ('不喜欢', '不要', '别推', '不想吃')):
                out.update(intent='clarify', question='你这次更想吃什么口味或品类？')
                return out
            out['topic'] = topic
            clause = next(c for c in clauses if topic in c)
            local_temporary = any(w in clause for w in ('今天', '这次', '现在', '暂时', '本次', '今晚', '中午'))
            local_permanent = any(w in clause for w in ('以后', '记住', '一直', '长期'))
            if local_permanent or ('喜欢' in clause and not local_temporary):
                out['proposals'].append({'memory_type': 'preference', 'content': {'key': 'preferred_tags', 'value': [topic]}})
            break
    persistent_forbid = []
    for clause in clauses:
        scoped_permanent = any(w in clause for w in ('以后', '记住', '一直', '再也', '忌口', '过敏', '长期'))
        scoped_temporary = any(w in clause for w in ('今天', '这次', '现在', '暂时', '本次', '今晚', '中午'))
        if scoped_permanent and scoped_temporary and any(w in clause for w in ('不吃', '别推', '过敏')):
            out.update(intent='clarify', question='请把这次的忌口和需要长期记住的忌口分开说明。')
            out['proposals'] = []
            return out
        forbidden = [tag for tag in ('辣', '蛋', '花生', '海鲜', '牛肉', '奶')
                     if re.search(r'(不吃|不能吃|不想吃|不喜欢|别推|不要|避免|忌口|过敏)[^，。；]{0,10}' + re.escape(tag), clause)
                     or re.search(re.escape(tag) + r'[^，。；]{0,3}过敏', clause)]
        if scoped_temporary and not scoped_permanent:
            out['temporary_forbid'].extend(forbidden)
        else:
            persistent_forbid.extend(forbidden)
    if persistent_forbid:
        out['proposals'].append({'memory_type': 'constraint', 'content': {
            'key': 'dietary_forbid', 'value': list(dict.fromkeys(persistent_forbid))}})
    match = re.search(r'(\d{1,4}(?:\.\d{1,2})?)\s*(?:元|块)?\s*(以内|以下|封顶|左右)', text)
    match = match or re.search(r'(预算|不超过|最多|低于)\s*(\d{1,4}(?:\.\d{1,2})?)\s*元', text)
    if match:
        value = match.group(1) if match.group(1).replace('.', '').isdigit() else match.group(2)
        out['budget_max'] = float(value)
    elif any(w in text for w in ('便宜点', '便宜一点', '太贵')):
        prices = []
        for m in (task or {}).get('merchants', []):
            nums = re.findall(r'(?:人均|价格)(?:约)?\s*(\d+(?:\.\d+)?)\s*元', m.get('reason', ''))
            prices.extend(float(n) for n in nums)
        if prices:
            out['budget_max'] = round(min(prices) * .8, 2)
        else:
            out.update(intent='clarify', question='你希望控制在多少元以内？')
    negative = any(w in text for w in ('不喜欢', '别推', '不要再', '拉黑'))
    if negative and any(w in text for w in ('家', '商家', '店')):
        merchants = (task or {}).get('merchants', [])
        ordinal = re.search(r'第([一二三四五六七八九十两\d]+)家', text)
        index = number(ordinal.group(1)) if ordinal else None
        target = None
        if index and index <= len(merchants):
            target = merchants[index - 1]
        if target is None:
            named = [m for m in merchants if m.get('name') and m['name'] in text]
            if len(named) == 1:
                target = named[0]
            elif not ordinal and len(merchants) == 1:
                target = merchants[0]
        if target:
            p = {'memory_type': 'constraint', 'content': {'key': 'blocked_merchants', 'value': [target['merchant_id']]}}
            if not permanent:
                p['expires_at'] = to_utc_iso(clock + timedelta(days=30))
            out['proposals'].append(p)
            out['intent'] = 'refresh'
        else:
            out.update(intent='clarify', question='你指的是哪一家？请说“第几家”或完整商家名。')
    timing = {}
    if any(w in text for w in ('少打扰', '不要频繁打扰', '别频繁打扰')):
        timing.update(max_per_day=2, cooldown_minutes=180)
    if any(w in text for w in ('工作时', '上班时')) and any(w in text for w in ('别', '不要', '少')):
        timing['quiet_hours'] = [[9, 18]]
    if '午饭前' in text:
        timing['preferred_hours'] = [[11, 12]]
    count = re.search(r'每天(?:最多|不超过)?([一二三四五六七八九十两\d]+)次', text)
    if count and number(count.group(1)) and 1 <= number(count.group(1)) <= 10:
        timing['max_per_day'] = number(count.group(1))
    if timing:
        timing['utc_offset_minutes'] = 480
        out['proposals'].append({'memory_type': 'instruction', 'content': {
            'key': 'delivery_preferences', 'value': json.dumps(timing, ensure_ascii=False, sort_keys=True)}})
    elif '打扰' in text and permanent:
        out['proposals'].append({'memory_type': 'instruction', 'content': {'key': 'instruction', 'value': text[:1000]}})
    if out['proposals'] and out['intent'] == 'need':
        out['intent'] = 'correct'
    if text in ('推荐', '帮我推荐', '吃什么', '你好', '帮我选'):
        out.update(intent='clarify', question='你今天想吃什么口味或品类？例如清淡、面食。')
    if permanent and not out['proposals'] and out['intent'] == 'need':
        out.update(intent='clarify', question='请具体说明要记住的口味、商家或打扰频率。')
    return out


def explicit_content(message):
    proposals = interpret(message)['proposals']
    return (proposals[0]['memory_type'], proposals[0]['content']) if proposals else None
