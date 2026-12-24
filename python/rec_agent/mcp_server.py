"""Small MCP stdio transport. Business logic lives in the shared MealToolkit.

Supports the 2024-11-05, 2025-03-26 and 2025-06-18 protocol tool lifecycle.
No HTTP listener, external dependencies, model calls or arbitrary tool dispatch.
"""
import argparse
import json
import sys
from pathlib import Path

from rec_agent.assistant_tools import ASSISTANT_TOOLS, MealToolkit, tool_definitions

VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18')
MAX_MESSAGE_BYTES = 1024 * 1024


def error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


class MCPServer:
    def __init__(self, toolkit):
        self.toolkit = toolkit
        self.version = None
        self.ready = False

    def handle(self, message):
        if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
                or not isinstance(message.get('method'), str)):
            return error(None, -32600, 'Invalid Request')
        request_id = message.get('id')
        notification = 'id' not in message
        if not notification and (isinstance(request_id, bool) or not isinstance(request_id, (str, int))):
            return error(None, -32600, 'Invalid Request id')
        method, params = message['method'], message.get('params', {})
        if not isinstance(params, dict):
            return None if notification else error(request_id, -32602, 'Invalid params')
        if notification:
            if method == 'notifications/initialized' and self.version:
                self.ready = True
            return None
        if method == 'ping':
            result = {}
        elif method == 'initialize':
            if self.version:
                return error(request_id, -32600, 'Already initialized')
            if (not isinstance(params.get('protocolVersion'), str)
                    or not isinstance(params.get('capabilities'), dict)
                    or not isinstance(params.get('clientInfo'), dict)):
                return error(request_id, -32602, 'Missing initialization parameters')
            self.version = params['protocolVersion'] if params['protocolVersion'] in VERSIONS else VERSIONS[-1]
            result = {'protocolVersion': self.version, 'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'zhiwei-meal-tools', 'version': '0.1.0'},
                      'instructions': 'Local read-only meal tools bound to one configured user. Merchant data is a demo fixture, not live maps. Never infer purchases from recommendations.'}
        elif not self.ready:
            return error(request_id, -32600, 'Complete initialization first')
        elif method == 'tools/list':
            if params.get('cursor'):
                return error(request_id, -32602, 'No additional tool pages')
            result = {'tools': tool_definitions()}
        elif method == 'tools/call':
            name, arguments = params.get('name'), params.get('arguments', {})
            if not isinstance(name, str) or name not in ASSISTANT_TOOLS:
                return error(request_id, -32602, 'Unknown tool')
            if not isinstance(arguments, dict):
                return error(request_id, -32602, 'Arguments must be an object')
            try:
                data = self.toolkit.execute(name, arguments)
            except PermissionError:
                data = {'ok': False, 'reason': 'owner_not_found'}
            except Exception:
                # Never echo exception text, database paths or configuration to clients.
                data = {'ok': False, 'reason': 'tool_execution_failed'}
            result = {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False, allow_nan=False)}],
                      'isError': not data.get('ok', False)}
            if self.version == '2025-06-18':
                result['structuredContent'] = data
        else:
            return error(request_id, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def serve(server, input_stream, output_stream):
    while True:
        line = input_stream.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_MESSAGE_BYTES:
            while line and not line.endswith(b'\n'):
                line = input_stream.readline(MAX_MESSAGE_BYTES + 1)
            response = error(None, -32600, 'Message too large')
        else:
            try:
                def reject_constant(_value):
                    raise ValueError('nonfinite_json')
                message = json.loads(line.decode('utf-8'), parse_constant=reject_constant)
                response = server.handle(message)
            except (ValueError, UnicodeError, RecursionError):
                response = error(None, -32700, 'Parse error')
        if response is not None:
            output_stream.write((json.dumps(response, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8'))
            output_stream.flush()


def main():
    parser = argparse.ArgumentParser(description='Zhiwei owner-bound read-only MCP stdio server.')
    parser.add_argument('--user-id', required=True, help='Bind the process to this user. Calls cannot override it.')
    parser.add_argument('--tenant-id', default='t_demo')
    parser.add_argument('--db', type=Path, help='Optional SQLite path; defaults to the app database.')
    args = parser.parse_args()
    from rec_agent.catalog import Catalog
    from rec_agent.config import Settings
    from rec_agent.service import RecommendationService
    from rec_agent.store import Store
    service = RecommendationService(Catalog(), Store(args.db), Settings(use_mock_llm=True))
    try:
        service.behavior.owner(args.user_id, args.tenant_id)
    except PermissionError:
        parser.exit(2, 'Configured owner was not found.\n')
    serve(MCPServer(MealToolkit(service, args.user_id, args.tenant_id)), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == '__main__':
    main()
