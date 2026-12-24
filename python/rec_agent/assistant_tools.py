"""Owner-bound, deterministic meal tools shared by chat, HTTP and MCP."""
import re
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from rec_agent.models import Scene
from rec_agent.timeutil import to_utc_iso


class ToolInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class MealBudget(ToolInput):
    total_budget: float = Field(gt=0, le=100000, description='Total budget in CNY.')
    meals: int = Field(ge=1, le=1000, description='Number of meals still to pay for.')
    already_spent: float = Field(default=0, ge=0, le=100000)

    @field_validator('total_budget', 'already_spent')
    @classmethod
    def cents_only(cls, value):
        if Decimal(str(value)) != Decimal(str(value)).quantize(Decimal('.01')):
            raise ValueError('amount_must_use_cents')
        return value


class RecentMeals(ToolInput):
    days: int = Field(default=7, ge=1, le=90)
    limit: int = Field(default=10, ge=1, le=50)


class NearbyMerchants(ToolInput):
    lng: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    radius_m: int = Field(default=3000, ge=100, le=10000)
    max_price: float = Field(default=0, ge=0, le=100000, description='0 means no additional budget cap.')
    category: str = Field(default='', max_length=40)
    limit: int = Field(default=5, ge=1, le=10)


class NavigationLinks(ToolInput):
    merchant_id: str = Field(min_length=1, max_length=100)


DEFINITIONS = {
    'calculate_meal_budget': ('餐费怎么算', '按总预算、已花金额和剩余餐数计算每餐上限，精确到分，不修改推荐预算。', MealBudget),
    'get_recent_meals': ('最近吃过什么', '只查询当前用户手动确认的真实消费，排除撤销记录并按消费链去重。', RecentMeals),
    'search_local_merchants': ('附近有什么', '筛选本地样例餐厅，遵守预算、忌口和拉黑约束；不是实时地图搜索。', NearbyMerchants),
    'get_navigation_links': ('这家怎么走', '为目录内商家生成地图查看和步行路线链接，不访问地图、不获取实时路线。', NavigationLinks),
}
ASSISTANT_TOOLS = frozenset(DEFINITIONS)


def tool_definitions():
    return [{'name': name, 'title': title, 'description': description,
             'inputSchema': model.model_json_schema(),
             'annotations': {'readOnlyHint': True, 'destructiveHint': False,
                             'idempotentHint': True, 'openWorldHint': False}}
            for name, (title, description, model) in DEFINITIONS.items()]


class MealToolkit:
    def __init__(self, service, user_id, tenant_id='t_demo', session_context=None):
        self.service, self.user_id, self.tenant_id = service, user_id, tenant_id
        self.context = session_context or {}

    def execute(self, name, arguments):
        self.service.behavior.owner(self.user_id, self.tenant_id)
        if name not in DEFINITIONS:
            return {'ok': False, 'reason': 'unknown_assistant_tool'}
        try:
            args = DEFINITIONS[name][2].model_validate(arguments)
        except (ValidationError, TypeError):
            return {'ok': False, 'reason': 'invalid_tool_arguments'}
        return {'ok': True, 'tool': name, **getattr(self, name)(args)}

    def calculate_meal_budget(self, args):
        remaining = Decimal(str(args.total_budget)) - Decimal(str(args.already_spent))
        per_meal = (max(remaining, Decimal(0)) / args.meals).quantize(Decimal('.01'), rounding=ROUND_DOWN)
        return {'currency': 'CNY', 'total_budget': args.total_budget, 'already_spent': args.already_spent,
                'remaining': float(remaining), 'meals': args.meals, 'per_meal': float(per_meal),
                'unallocated': float(max(remaining, Decimal(0)) - per_meal * args.meals),
                'over_budget': float(max(-remaining, Decimal(0))), 'source': 'user_provided_numbers',
                'note': '仅做计算，不会修改个人预算或午餐计划。'}

    def get_recent_meals(self, args):
        from rec_agent.learning import decisions
        now = self.service.behavior.clock()
        start, end = to_utc_iso(now - timedelta(days=args.days)), to_utc_iso(now)
        events = self.service.behavior.events(self.user_id, self.tenant_id, start=start, end=end,
                                             event_type='consume', active_only=True)
        events = [event for event, _ in decisions(events, self.service.settings, learnable_only=False)]
        events.sort(key=lambda event: event['event_time'], reverse=True)
        items = [{'event_id': e['event_id'], 'event_time': e['event_time'],
                  'merchant_name': e.get('facts', {}).get('merchant_name', '未命名商家'),
                  'category': e.get('facts', {}).get('category', ''),
                  'amount': e['metadata'].get('amount')} for e in events[:args.limit]]
        total = sum((Decimal(str(e['metadata']['amount'])) for e in events if 'amount' in e['metadata']), Decimal(0))
        return {'days': args.days, 'start': start, 'end': end, 'count': len(events),
                'total_amount': float(total), 'items': items, 'truncated': len(events) > args.limit,
                'source': 'user_confirmed_consumption',
                'note': '只统计已确认且未撤销的消费；没有记录不代表没有吃饭。'}

    def search_local_merchants(self, args):
        snapshot = self.service.snapshots.build(self.user_id)
        snapshot.user_initiated = True
        caps = [cap for cap in (snapshot.hard.budget_max, self.context.get('budget_max'), args.max_price or None)
                if cap is not None]
        if caps:
            snapshot.hard.budget_max = min(caps)
        snapshot.hard.dietary_forbid = list(dict.fromkeys(
            snapshot.hard.dietary_forbid + self.context.get('temporary_forbid', [])))
        scene = Scene(scene_id='assistant-local-search', trigger='refresh',
                      occurred_at=to_utc_iso(self.service.behavior.clock()),
                      location={'lng': args.lng, 'lat': args.lat}, radius_m=args.radius_m)
        candidates = self.service.engine.run(snapshot, scene).candidates
        candidates = [c for c in candidates if not args.category or c.category == args.category]
        candidates.sort(key=lambda c: (c.distance_m, c.avg_price, c.merchant_id))
        return {'source': 'local_fixture_catalog', 'is_demo_data': True,
                'note': '以下为本地样例商家，营业、价格和位置不是实时信息；已按现有约束筛选。',
                'budget_max': snapshot.hard.budget_max, 'radius_m': args.radius_m,
                'items': [{'merchant_id': c.merchant_id, 'name': c.name, 'category': c.category,
                           'avg_price': c.avg_price, 'distance_m': c.distance_m,
                           'products': [{'name': p.name, 'price': p.price} for p in c.products],
                           'evidence_id': c.evidence_id} for c in candidates[:args.limit]]}

    def get_navigation_links(self, args):
        merchant = self.service.catalog.get_merchant(args.merchant_id)
        if merchant is None:
            return {'ok': False, 'reason': 'merchant_not_found'}
        coordinate = f'{merchant.lat},{merchant.lng}'
        return {'merchant_id': merchant.merchant_id, 'name': merchant.name,
                'links': [{'label': '在地图中查看', 'url': 'https://www.google.com/maps/search/?' +
                           urlencode({'api': '1', 'query': coordinate})},
                          {'label': '查看步行路线', 'url': 'https://www.google.com/maps/dir/?' +
                           urlencode({'api': '1', 'destination': coordinate, 'travelmode': 'walking'})}],
                'source': 'local_fixture_catalog', 'is_demo_data': True,
                'note': '链接使用样例商家坐标，请核对实际位置。尚未查询路线、路况或预计用时；点击后会打开外部地图。'}


def plan_assistant_tool(service, message, scene=None, task=None):
    """Narrow supported requests; ambiguous calculation requests ask for parameters."""
    text = message.strip().rstrip('。！!')
    budget = re.fullmatch(r'(?:帮我算餐费[，,：:]?)?(\d+(?:\.\d{1,2})?)元分(\d+)餐(?:[，,](?:帮我)?算餐费)?', text)
    if budget:
        return 'calculate_meal_budget', {'total_budget': float(budget[1]), 'meals': int(budget[2])}
    if text in ('帮我算餐费', '算餐费', '餐费预算'):
        return 'ask_user', {'question': '总预算多少元、还要吃几餐？例如：150元分5餐，帮我算餐费。'}
    recent = re.fullmatch(r'最近(?:(\d+)天)?(?:吃过什么|吃了什么)', text)
    if recent:
        return 'get_recent_meals', {'days': int(recent[1] or 7)}
    nearby = re.fullmatch(r'(?:查|找)(?:一下)?附近(?:餐厅|饭店)(?:[，,](\d+(?:\.\d{1,2})?)元以内)?', text)
    if nearby:
        if scene is None:
            return 'ask_user', {'question': '请先提供当前位置（scene.location），再查询附近餐厅。'}
        scene = Scene.model_validate(scene)
        return 'search_local_merchants', {'lng': scene.location.lng, 'lat': scene.location.lat,
                                          'radius_m': min(10000, max(100, scene.radius_m)),
                                          'max_price': float(nearby[1] or 0)}
    target = re.fullmatch(r'(.+?)怎么走', text)
    if target:
        matches = [m for m in service.catalog.all_merchants() if m.name == target[1]]
        ordinal = re.fullmatch(r'第([一二三123])家', target[1])
        if ordinal:
            index = {'一': 0, '二': 1, '三': 2, '1': 0, '2': 1, '3': 2}[ordinal[1]]
            merchants = (task or {}).get('merchants', [])
            matches = [service.catalog.get_merchant(merchants[index]['merchant_id'])] if index < len(merchants) else []
        if len(matches) == 1 and matches[0]:
            return 'get_navigation_links', {'merchant_id': matches[0].merchant_id}
        return 'ask_user', {'question': '你想去哪家？请说出完整商家名，或在有推荐结果时说“第一家怎么走”。'}
    return None


def render_assistant_tool(result):
    if not result.get('ok'):
        return '工具未能完成，请检查参数范围后重试。'
    name = result['tool']
    if name == 'calculate_meal_budget':
        if result['over_budget']:
            return f"已超出总预算 {result['over_budget']:.2f} 元，剩余餐费预算为 0 元。" + result['note']
        return (f"总预算 {result['total_budget']:.2f} 元，已花 {result['already_spent']:.2f} 元，"
                f"剩余 {result['remaining']:.2f} 元。还要吃 {result['meals']} 餐，每餐最多 {result['per_meal']:.2f} 元。" + result['note'])
    if name == 'get_recent_meals':
        lines = [f"最近 {result['days']} 天，有 {result['count']} 次已确认消费，合计 {result['total_amount']:.2f} 元。"]
        lines.extend(f"{item['merchant_name']} · {item['amount']:.2f} 元" if item['amount'] is not None else item['merchant_name'] for item in result['items'])
        return '\n'.join(lines + [result['note']])
    if name == 'search_local_merchants':
        lines = [result['note']]
        lines.extend(f"{item['name']} · {item['category']} · 人均约 {item['avg_price']:.2f} 元 · 直线距离约 {item['distance_m']:.0f} 米" for item in result['items'])
        return '\n'.join(lines if result['items'] else lines + ['没有符合当前位置和约束的样例餐厅。'])
    return result['name'] + '的地图入口已生成。' + result['note']
