import io
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rec_agent.assistant_tools import MealToolkit, tool_definitions
from rec_agent.behavior import UserEvent
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.conversation import ConversationService
from rec_agent.mcp_server import MAX_MESSAGE_BYTES, MCPServer, serve
from rec_agent.models import MessageRequest
from rec_agent.service import RecommendationService
from rec_agent.store import Store
from rec_agent.timeutil import to_utc_iso

UID, TID = 'u_newcomer', 't_demo'
SCENE = {'scene_id': 'tool-test', 'trigger': 'refresh', 'occurred_at': '2026-12-24T04:00:00Z',
         'location': {'lng': 121.47, 'lat': 31.23}}


@pytest.fixture
def service(tmp_path):
    return RecommendationService(Catalog(), Store(tmp_path / 'tools.db'), Settings(use_mock_llm=True))


def toolkit(service, uid=UID):
    return MealToolkit(service, uid, TID)


def say(service, text, **kwargs):
    return ConversationService(service).message('tool-chat', MessageRequest(
        user_id=UID, tenant_id=TID, message=text, scene=SCENE, **kwargs))


def test_money_rounds_down_and_never_changes_preferences(service):
    result = toolkit(service).execute('calculate_meal_budget', {'total_budget': 100, 'meals': 3})
    assert result['per_meal'] == 33.33 and result['unallocated'] == .01
    assert not service.store.list_memories(UID, TID)
    result = toolkit(service).execute('calculate_meal_budget', {'total_budget': 100, 'already_spent': 40, 'meals': 3})
    assert result['per_meal'] == 20
    result = toolkit(service).execute('calculate_meal_budget', {'total_budget': 30, 'already_spent': 50, 'meals': 3})
    assert result['per_meal'] == 0 and result['over_budget'] == 20


@pytest.mark.parametrize('arguments', [
    {'total_budget': 10, 'meals': 0}, {'total_budget': 10, 'meals': True},
    {'total_budget': float('nan'), 'meals': 2}, {'total_budget': float('inf'), 'meals': 2},
    {'total_budget': 10.001, 'meals': 2}, {'total_budget': '10', 'meals': 2},
    {'total_budget': 10, 'meals': 2, 'user_id': 'u_noodle_regular'},
])
def test_invalid_inputs_and_owner_override_are_rejected(service, arguments):
    assert toolkit(service).execute('calculate_meal_budget', arguments)['ok'] is False


def test_history_confirmation_dedup_undo_time_window_and_owner(service):
    now = service.behavior.clock()
    product = service.catalog.get_merchant('m_noodle_1').products[0]

    def record(key, **extra):
        return service.behavior.record(UserEvent(user_id=UID, event_type='consume', merchant_id='m_noodle_1',
            product_id=product.product_id, idempotency_key=key, event_time=to_utc_iso(now-timedelta(days=1)),
            metadata={'confirmed': True, 'amount': 20, 'decision_id': 'one-meal'}, **extra))['event']

    record('meal-one', learn=False)
    last = record('same-meal-again', learn=False)
    service.behavior.record(UserEvent(user_id=UID, event_type='select', merchant_id='m_salad_1', idempotency_key='select-only'))
    assert toolkit(service).execute('get_recent_meals', {})['count'] == 1
    assert toolkit(service, 'u_noodle_regular').execute('get_recent_meals', {})['count'] == 0
    service.behavior.record(UserEvent(user_id=UID, event_type='undo', idempotency_key='undo-latest',
                                     metadata={'target_event_id': last['event_id']}))
    # Older confirmation in the same chain remains valid until it too is revoked.
    assert toolkit(service).execute('get_recent_meals', {})['count'] == 1
    for event in service.behavior.events(UID, TID, event_type='consume', active_only=True):
        service.behavior.record(UserEvent(user_id=UID, event_type='undo', idempotency_key='undo:' + event['event_id'],
                                         metadata={'target_event_id': event['event_id']}))
    assert toolkit(service).execute('get_recent_meals', {})['count'] == 0
    with pytest.raises(PermissionError):
        MealToolkit(service, UID, 'other_tenant').execute('get_recent_meals', {})


def test_nearby_obeys_hard_and_session_constraints(service):
    from rec_agent.memory import MemoryPolicy
    MemoryPolicy(service.store).propose(UID, TID, {'memory_type': 'constraint', 'source': 'user_explicit',
        'content': {'key': 'dietary_forbid', 'value': ['辣']}, 'evidence_ref': 'test'}, trusted=True)
    result = MealToolkit(service, UID, TID, {'budget_max': 30, 'temporary_forbid': ['蛋']}).execute(
        'search_local_merchants', {'lng': 121.47, 'lat': 31.23, 'max_price': 100})
    assert result['is_demo_data'] and result['budget_max'] == 30
    assert result['items']
    for item in result['items']:
        merchant = service.catalog.get_merchant(item['merchant_id'])
        assert item['avg_price'] <= 30 and item['distance_m'] <= result['radius_m']
        assert not {'辣', '蛋'}.intersection(merchant.tags)
        assert all(p['price'] <= 30 for p in item['products'])
    assert not toolkit(service).execute('search_local_merchants', {'lng': 181, 'lat': 31})['ok']


def test_navigation_only_uses_known_catalog_coordinates(service):
    result = toolkit(service).execute('get_navigation_links', {'merchant_id': 'm_noodle_1'})
    assert result['ok'] and result['is_demo_data']
    assert len(result['links']) == 2
    assert all(link['url'].startswith('https://www.google.com/maps/') for link in result['links'])
    assert toolkit(service).execute('get_navigation_links', {'merchant_id': 'https://evil.example'})['ok'] is False


@pytest.mark.parametrize('message,name', [
    ('150元分5餐，帮我算餐费', 'calculate_meal_budget'),
    ('最近7天吃过什么', 'get_recent_meals'), ('查附近餐厅，30元以内', 'search_local_merchants'),
    ('清汤面馆怎么走', 'get_navigation_links'),
])
def test_chat_uses_tools_without_llm_and_records_results(service, message, name):
    class NoModel:
        def complete(self, *args, **kwargs):
            raise AssertionError('A deterministic tool request must not call the LLM')
    service.settings.use_mock_llm = False
    service.loop.llm = NoModel()
    result = say(service, message)
    assert result['state'] == 'completed' and result['recommendation'] is None
    assert result['metrics']['model_calls'] == 0
    assert result['tool_results'][0]['tool'] == name
    assert result['tool_results'][0]['ok']
    assert any(event['kind'] == 'tool_result' and event['tool'] == name for event in service.store.run_events(result['run_id']))
    assert not service.store.list_memories(UID, TID)


def test_chat_calculation_preserves_existing_recommendation_budget_and_retries(service):
    say(service, '30元以内')
    before = service.store.get_session('tool-chat', UID, TID)['budget_max']
    first = say(service, '150元分5餐，帮我算餐费', message_id='stable-tool-message')
    assert first['tool_results'][0]['per_meal'] == 30
    assert say(service, '150元分5餐，帮我算餐费', message_id='stable-tool-message') == first
    assert service.store.get_session('tool-chat', UID, TID)['budget_max'] == before


def test_missing_parameters_ask_then_resume_and_sse_contains_result(service):
    assert say(service, '帮我算餐费')['state'] == 'awaiting_user'
    assert say(service, '150元分5餐，帮我算餐费')['state'] == 'completed'
    import rec_agent.api as api
    from unittest.mock import patch
    with patch.object(api, 'service', service), TestClient(api.app) as client:
        tools = client.get('/v1/assistant-tools').json()['tools']
        assert len(tools) == 4
        response = client.post('/v1/sessions/stream-tools/messages/stream', json={
            'user_id': UID, 'tenant_id': TID, 'message': '150元分5餐，帮我算餐费', 'message_id': 'sse-tool', 'scene': SCENE})
        assert response.status_code == 200
        assert 'event: result' in response.text and 'calculate_meal_budget' in response.text
        assert client.post(f'/v1/users/{UID}/assistant-tools/get_recent_meals?tenant_id=bad', json={}).status_code == 404
        assert client.post(f'/v1/users/{UID}/assistant-tools/arbitrary_code', json={}).status_code == 404
        assert client.post(f'/v1/users/{UID}/assistant-tools/get_recent_meals', json={'user_id': 'another'}).json()['ok'] is False


def initialized_server(service, version='2025-06-18'):
    server = MCPServer(toolkit(service))
    response = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': version, 'capabilities': {}, 'clientInfo': {'name': 'pytest', 'version': '1'}}})
    assert response['result']['capabilities']['tools'] == {'listChanged': False}
    assert server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) is None
    return server


def test_mcp_handshake_capabilities_tool_calls_and_errors(service):
    assert MCPServer(toolkit(service)).handle({'jsonrpc': '2.0', 'id': 0, 'method': 'tools/list'})['error']['code'] == -32600
    server = initialized_server(service)
    listed = server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']
    assert {tool['name'] for tool in listed} == {tool['name'] for tool in tool_definitions()}
    result = server.handle({'jsonrpc': '2.0', 'id': 'budget', 'method': 'tools/call', 'params': {
        'name': 'calculate_meal_budget', 'arguments': {'total_budget': 100, 'meals': 3}}})['result']
    assert result['structuredContent']['per_meal'] == 33.33 and not result['isError']
    assert json.loads(result['content'][0]['text']) == result['structuredContent']
    assert server.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'delete_memory'}})['error']['code'] == -32602
    invalid = server.handle({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
        'name': 'get_recent_meals', 'arguments': {'user_id': 'another'}}})['result']
    assert invalid['isError']
    assert server.handle({'jsonrpc': '2.0', 'id': 5, 'method': 'shell/run'})['error']['code'] == -32601
    older = initialized_server(service, '2024-11-05')
    result = older.handle({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'get_recent_meals'}})['result']
    assert 'structuredContent' not in result


def test_mcp_stdio_malformed_oversize_messages_and_unicode(service):
    messages = b'not json\n' + b'x' * (MAX_MESSAGE_BYTES+1) + b'\n' + json.dumps({
        'jsonrpc': '2.0', 'id': '中文', 'method': 'ping'}, ensure_ascii=False).encode() + b'\n'
    output = io.BytesIO()
    serve(MCPServer(toolkit(service)), io.BytesIO(messages), output)
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [r.get('error', {}).get('code') for r in responses] == [-32700, -32600, None]
    assert responses[-1]['id'] == '中文'


def test_real_mcp_subprocess_stdout_is_only_protocol(tmp_path):
    root = Path(__file__).resolve().parents[1]
    messages = [
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'smoke', 'version': '1'}}},
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
            'name': 'calculate_meal_budget', 'arguments': {'total_budget': 150, 'meals': 5}}},
    ]
    result = subprocess.run([sys.executable, '-m', 'rec_agent.mcp_server', '--user-id', UID,
                             '--db', str(tmp_path/'mcp.db')], cwd=root,
                            input=''.join(json.dumps(m)+'\n' for m in messages).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    assert result.returncode == 0
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(responses) == 3
    assert responses[-1]['result']['structuredContent']['per_meal'] == 30
