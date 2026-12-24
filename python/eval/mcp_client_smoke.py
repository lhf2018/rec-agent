"""Interoperability check using the official MCP Python client in an optional env.

Run: uv run --no-project --with mcp python eval/mcp_client_smoke.py --server-python .venv/Scripts/python.exe
The server uses an isolated temporary database and never calls a model provider.
"""
import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def is_error(result):
    return getattr(result, 'is_error', getattr(result, 'isError', False))


async def check(server_python):
    with tempfile.TemporaryDirectory(prefix='zhiwei-mcp-') as directory:
        params = StdioServerParameters(command=str(server_python), args=[
            '-m', 'rec_agent.mcp_server', '--user-id', 'u_newcomer',
            '--db', str(Path(directory) / 'smoke.db')], env={'PYTHONPATH': str(ROOT)})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                initialized = await session.initialize()
                tools = await session.list_tools()
                assert len(tools.tools) == 4
                budget = await session.call_tool('calculate_meal_budget', {'total_budget': 100, 'meals': 3})
                data = json.loads(budget.content[0].text)
                assert not is_error(budget) and data['per_meal'] == 33.33
                recent = await session.call_tool('get_recent_meals', {'days': 7})
                assert json.loads(recent.content[0].text)['count'] == 0
                nearby = await session.call_tool('search_local_merchants', {'lng': 121.47, 'lat': 31.23, 'max_price': 30})
                assert json.loads(nearby.content[0].text)['is_demo_data']
                links = await session.call_tool('get_navigation_links', {'merchant_id': 'm_noodle_1'})
                assert len(json.loads(links.content[0].text)['links']) == 2
                rejected = await session.call_tool('get_recent_meals', {'user_id': 'u_noodle_regular'})
                assert is_error(rejected)
                server_info = getattr(initialized, 'server_info', None) or getattr(initialized, 'serverInfo')
                print(json.dumps({'passed': True, 'server': server_info.name,
                                  'tool_count': len(tools.tools), 'checks': [
                    'official_client_handshake', 'all_four_tools', 'cents_rounding', 'owner_override_rejected']}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--server-python', type=Path, default=Path(sys.executable))
    args = parser.parse_args()
    asyncio.run(check(args.server_python.resolve()))
