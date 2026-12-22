"""Validated memory proposals and bounded, source-labelled context assembly."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rec_agent.timeutil import to_utc, to_utc_iso, utc_now


class MemoryContent(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    key: Literal['dietary_forbid', 'blocked_merchants', 'preferred_tags',
                 'long_term_categories', 'frequent_merchants', 'instruction', 'event', 'delivery_preferences']
    value: list[str] | str


class MemoryProposal(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    operation: Literal['add', 'update', 'invalidate'] = 'add'
    memory_id: str | None = None
    memory_type: Literal['episodic', 'preference', 'constraint', 'instruction']
    content: MemoryContent
    source: Literal['user_explicit', 'behavior_inferred', 'system_seed', 'feedback']
    confidence: float = Field(default=1.0, ge=0, le=1)
    expires_at: str | None = None
    evidence_ref: str | None = None


PRIORITY = {'behavior_inferred': 0, 'system_seed': 1, 'feedback': 2, 'user_explicit': 3}
KEY_TYPES = {'dietary_forbid': 'constraint', 'blocked_merchants': 'constraint',
             'preferred_tags': 'preference', 'long_term_categories': 'preference',
             'frequent_merchants': 'preference', 'instruction': 'instruction', 'delivery_preferences': 'instruction', 'event': 'episodic'}


from rec_agent.understanding import explicit_content


class MemoryPolicy:
    def __init__(self, store):
        self.store = store

    def propose(self, user_id, tenant_id, proposal, *, trusted=False, message='', evidence_ref=None, run_id=None, evidence_proposals=None):
        # Never trace arbitrary raw proposals (they can include credentials or spoofed ownership).
        try:
            p = MemoryProposal.model_validate(proposal).model_dump()
            result = self._apply(user_id, tenant_id, p, trusted, message, evidence_ref, evidence_proposals)
        except (ValidationError, ValueError, TypeError):
            result = {'ok': False, 'reason': 'invalid_memory_proposal'}
        if run_id:
            self.store.run_event(run_id, 'memory_proposal', proposal={
                k: proposal.get(k) for k in ('operation', 'memory_type', 'source', 'memory_id')
            } if isinstance(proposal, dict) else {}, result=result)
        return result

    def _apply(self, uid, tid, p, trusted, message, evidence_ref, evidence_proposals):
        key, value = p['content']['key'], p['content']['value']
        if KEY_TYPES[key] != p['memory_type'] or not value:
            raise ValueError('content_type')
        if key not in ('instruction', 'event', 'delivery_preferences') and (not isinstance(value, list) or
                len(value) > 30 or any(not v or len(v) > 100 for v in value)):
            raise ValueError('content_value')
        if key in ('instruction', 'event', 'delivery_preferences') and (not isinstance(value, str) or len(value) > 2000):
            raise ValueError('content_length')
        if p['expires_at']:
            exp = to_utc(p['expires_at'])
            if not exp or exp <= utc_now():
                raise ValueError('expired')
            p['expires_at'] = to_utc_iso(exp)
        if key == 'delivery_preferences':
            from rec_agent.timing import DeliveryPreferences
            DeliveryPreferences.model_validate(json.loads(value))
        if not trusted:
            from rec_agent.understanding import interpret
            eligible = evidence_proposals if evidence_proposals is not None else interpret(message)['proposals']
            extracted = next((v for v in eligible if v['memory_type'] == p['memory_type'] and v['content'] == p['content']), None)
            if (p['source'] != 'user_explicit' or not extracted or p['operation'] != 'add'):

                return {'ok': False, 'reason': 'explicit_user_evidence_required'}
            p['evidence_ref'] = evidence_ref
            p['expires_at'] = extracted.get('expires_at')
        with self.store._conn():
            old = None
            if p['operation'] != 'add':
                old = self.store.get_memory(uid, tid, p['memory_id'])
                if not old or old['status'] != 'active':
                    return {'ok': False, 'reason': 'memory_not_found'}
                if p['operation'] == 'invalidate':
                    self.store.memory_status(uid, tid, old['memory_id'], 'deleted')
                    return {'ok': True, 'memory_id': old['memory_id'], 'reason': 'deleted'}
            active = self.store.list_memories(uid, tid)
            conflicts = [m for m in active if m['memory_type'] == p['memory_type'] and
                         m['content']['key'] == key and p['memory_type'] != 'episodic']
            if old and all(m['memory_id'] != old['memory_id'] for m in conflicts):
                conflicts.append(old)
            if any(PRIORITY[m['source']] > PRIORITY[p['source']] or
                   (PRIORITY[m['source']] == PRIORITY[p['source']] and
                    m['confidence'] > p['confidence']) for m in conflicts):
                return {'ok': False, 'reason': 'higher_priority_memory'}
            if key == 'delivery_preferences':
                merged = {}
                for m in conflicts:
                    merged.update(json.loads(m['content']['value']))
                merged.update(json.loads(p['content']['value']))
                from rec_agent.timing import DeliveryPreferences
                p['content']['value'] = json.dumps(DeliveryPreferences.model_validate(merged).model_dump(), sort_keys=True)
            if p['operation'] == 'add':
                same = next((m for m in conflicts if (m['content'] == p['content'] or
                             (p['memory_type'] == 'constraint' and set(p['content']['value']) <= set(m['content']['value']))) and
                             m['source'] == p['source'] and m['evidence_ref'] == p['evidence_ref']), None)
                if same:
                    return {'ok': True, 'reason': 'idempotent', 'memory_id': same['memory_id']}
            # Additive hard restrictions cannot erase a previous active restriction.
            if p['memory_type'] == 'constraint' and p['operation'] == 'add':
                p['content']['value'] = list(dict.fromkeys(
                    [v for m in conflicts for v in m['content']['value']] + p['content']['value']))
                if conflicts:
                    expiries = [m['expires_at'] for m in conflicts] + [p['expires_at']]
                    p['expires_at'] = max(expiries, key=to_utc) if all(expiries) else None
            for m in conflicts:
                self.store.memory_status(uid, tid, m['memory_id'], 'superseded')
            new = self.store.insert_memory(uid, tid, p)
            return {'ok': True, 'reason': 'accepted', 'memory_id': new['memory_id']}


def select_context(memories, message='', limit=20, max_chars=6000):
    # Hard constraints are supplied separately and never truncated by this soft-memory budget.
    ranked = sorted(memories, key=lambda m: (
        m['memory_type'] == 'constraint',
        any(str(v) in message for v in m['content'].get('value', []) if isinstance(v, str)),
        PRIORITY[m['source']], m['updated_at']), reverse=True)
    out, size = [], 0
    for m in ranked:
        row = {k: m[k] for k in ('memory_id', 'memory_type', 'content', 'source')}
        length = len(json.dumps(row, ensure_ascii=False))
        if len(out) >= limit or size + length > max_chars:
            continue
        size += length
        out.append(row)
    return out
