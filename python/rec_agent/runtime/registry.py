from __future__ import annotations

from typing import Any


TOOL_WHITELIST = frozenset(
    {
        "get_merchant_detail",
        "get_product_detail",
        "compare_candidates",
        "get_exposure_history",
        "supplement_recall",
        "submit_recommendation",
    }
)


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_merchant_detail": {
        "description": "Read merchant facts for an id in the closed candidate set.",
        "parameters": {
            "type": "object",
            "required": ["merchant_id"],
            "properties": {"merchant_id": {"type": "string"}},
        },
        "timeout_ms_key": "tool_timeout_ms",
    },
    "get_product_detail": {
        "description": "Read product facts; product must belong to an allowed merchant.",
        "parameters": {
            "type": "object",
            "required": ["product_id"],
            "properties": {"product_id": {"type": "string"}},
        },
        "timeout_ms_key": "tool_timeout_ms",
    },
    "compare_candidates": {
        "description": "Side-by-side compare two allowed merchant candidates.",
        "parameters": {
            "type": "object",
            "required": ["left_id", "right_id"],
            "properties": {
                "left_id": {"type": "string"},
                "right_id": {"type": "string"},
                "aspects": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["price", "distance", "category", "open_now", "score"],
                    },
                },
            },
        },
        "timeout_ms_key": "tool_timeout_ms",
    },
    "get_exposure_history": {
        "description": "Recent impression / not_interested summary for dedupe.",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
        },
        "timeout_ms_key": "tool_timeout_ms",
    },
    "supplement_recall": {
        "description": "At most once per run; re-hard-filters; bumps candidate version.",
        "parameters": {
            "type": "object",
            "properties": {
                "strategy": {
                    "type": "string",
                    "enum": ["widen_radius", "adjacent_category", "trending"],
                }
            },
        },
        "timeout_ms_key": "supplement_timeout_ms",
        "max_per_run": 1,
    },
    "submit_recommendation": {
        "description": "Terminate with structured merchants; Guard validates.",
        "parameters": {
            "type": "object",
            "required": ["merchants"],
            "properties": {
                "decision": {"type": "string", "enum": ["recommend", "skip"]},
                "merchants": {"type": "array"},
                "self_score": {"type": "number"},
            },
        },
        "timeout_ms_key": "tool_timeout_ms",
    },
}


PERSONAL_TOOLS = {'search_memory', 'propose_memory_update', 'ask_user'}
from rec_agent.profile_tools import PROFILE_TOOLS
PERSONAL_TOOLS |= PROFILE_TOOLS
from rec_agent.assistant_tools import ASSISTANT_TOOLS, tool_definitions
PERSONAL_TOOLS |= ASSISTANT_TOOLS
TOOL_WHITELIST = TOOL_WHITELIST | PERSONAL_TOOLS
from rec_agent.memory import MemoryProposal

TOOL_SCHEMAS.update({
    'search_memory': {'description': 'Search only current owner active memories.', 'parameters': {
        'type': 'object', 'properties': {'keyword': {'type': 'string'},
        'memory_type': {'type': 'string', 'enum': ['episodic', 'preference', 'constraint', 'instruction']}},
        'additionalProperties': False}},
    'ask_user': {'description': 'Pause and persist a clarification question.', 'parameters': {
        'type': 'object', 'required': ['question'], 'properties': {'question': {'type': 'string', 'minLength': 1, 'maxLength': 1000}},
        'additionalProperties': False}},
    'propose_memory_update': {
        'description': 'Propose an owner-bound memory write; runtime validates explicit user evidence.',
        'parameters': MemoryProposal.model_json_schema(),
    }
})

for _tool in tool_definitions():
    TOOL_SCHEMAS[_tool['name']] = {'description': _tool['description'], 'parameters': _tool['inputSchema']}

for _name in PROFILE_TOOLS:
    _props = {}
    _required = []
    if _name in ('get_preference_evidence', 'confirm_preference', 'reject_preference', 'correct_preference'):
        _props['preference_id'] = {'type': 'string'}
        _required.append('preference_id')
    if _name == 'correct_preference':
        _props['value'] = {'type': 'string', 'minLength': 1, 'maxLength': 100}
        _required.append('value')
    if _name in ('get_behavior_history', 'get_consumption_summary'):
        _props.update(start={'type': 'string'}, end={'type': 'string'})
    if _name == 'get_consumption_summary':
        _props['category'] = {'type': 'string'}
    if _name == 'get_behavior_history':
        _props['event_type'] = {'type': 'string'}
    if _name == 'record_feedback':
        _props['target_event_id'] = {'type': 'string'}
        _required.append('target_event_id')
    if _name == 'set_learning_privacy':
        _props.update(learning_enabled={'type': 'boolean'}, personalization_enabled={'type': 'boolean'})
    TOOL_SCHEMAS[_name] = {'description': 'Owner-bound profile operation; writes require exact user evidence.',
        'parameters': {'type': 'object', 'properties': _props, 'required': _required, 'additionalProperties': False}}


def _validate(value, schema):
    kind = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float), 'boolean': bool}
    if kind in types and (not isinstance(value, types[kind]) or (kind in ('integer', 'number') and isinstance(value, bool))):
        return False
    if 'enum' in schema and value not in schema['enum']:
        return False
    if isinstance(value, dict):
        props = schema.get('properties', {})
        if any(k not in value for k in schema.get('required', [])):
            return False
        if schema.get('additionalProperties') is False and set(value) - set(props):
            return False
        if any(not _validate(v, props[k]) for k, v in value.items() if k in props):
            return False
    if isinstance(value, list) and any(not _validate(v, schema.get('items', {})) for v in value):
        return False
    if isinstance(value, str) and not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', 100000):
        return False
    if isinstance(value, (int, float)) and not schema.get('minimum', float('-inf')) <= value <= schema.get('maximum', float('inf')):
        return False
    return True


class ToolRegistry:
    def names(self) -> list[str]:
        return sorted(TOOL_WHITELIST)

    def schema(self, name: str) -> dict[str, Any] | None:
        return TOOL_SCHEMAS.get(name)

    def is_allowed(self, name: str) -> bool:
        return name in TOOL_WHITELIST

    def as_openai_tools(self, names: list[str] | None = None) -> list[dict[str, Any]]:
        selected = names if names is not None else sorted(TOOL_WHITELIST)
        out: list[dict[str, Any]] = []
        for name in selected:
            if name not in TOOL_SCHEMAS:
                continue
            meta = TOOL_SCHEMAS[name]
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": meta.get("description") or name,
                        "parameters": meta.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
        return out

    def validate_args(self, name: str, args: dict[str, Any]) -> str | None:
        if name not in TOOL_WHITELIST:
            return "unknown_tool"
        schema = TOOL_SCHEMAS[name]["parameters"]
        if not isinstance(args, dict) or not _validate(args, schema):
            return 'invalid_argument:schema'
        if name == 'propose_memory_update':
            from rec_agent.memory import MemoryProposal
            try:
                MemoryProposal.model_validate(args)
            except Exception:
                return 'invalid_argument:memory_proposal'

        required = schema.get("required") or []
        for key in required:
            if key not in args or args[key] in (None, ""):
                return f"missing_argument:{key}"
        if name == "supplement_recall":
            strategy = args.get("strategy") or "widen_radius"
            if strategy not in {"widen_radius", "adjacent_category", "trending"}:
                return "invalid_argument:strategy"
        if name == "compare_candidates":
            aspects = args.get("aspects")
            if aspects is not None:
                allowed = {"price", "distance", "category", "open_now", "score"}
                if not isinstance(aspects, list) or any(a not in allowed for a in aspects):
                    return "invalid_argument:aspects"
        return None
