"""Task-independent, persisted state transitions. Models never own this graph."""
import json

from rec_agent.timeutil import to_utc_iso, utc_now


TRANSITIONS = {
    'received': {'context_ready', 'failed'},
    'context_ready': {'model_turn', 'validating', 'awaiting_user', 'failed', 'degraded'},
    'model_turn': {'tool_pending', 'validating', 'awaiting_user', 'degraded', 'failed'},
    'tool_pending': {'model_turn', 'validating', 'awaiting_user', 'degraded', 'failed'},
    'awaiting_user': {'context_ready', 'failed'},
    'validating': {'completed', 'degraded', 'failed', 'model_turn'},
    'completed': set(), 'degraded': set(), 'failed': set(),
}


class RunRuntime:
    def __init__(self, store):
        self.store = store

    def transition(self, run_id, target, reason, phase_data=None, pending=None, deadline_at=None):
        rejected = False
        with self.store._conn() as c:
            run = self.store.get_run(run_id)
            if run is None:
                raise ValueError('run_not_found')
            old = run['state']
            if target not in TRANSITIONS.get(old, set()):
                self.store.run_event(run_id, 'transition_rejected', previous=old, next=target, reason=reason)
                rejected = True
            else:
                c.execute('UPDATE runs SET state=?,phase_data=?,pending=?,deadline_at=?,updated_at=? WHERE run_id=?',
                          (target, json.dumps(phase_data if phase_data is not None else run['phase_data'], ensure_ascii=False),
                           json.dumps(pending if pending is not None else run['pending'], ensure_ascii=False),
                           to_utc_iso(deadline_at) if deadline_at else run['deadline_at'],
                           to_utc_iso(utc_now()), run_id))
                self.store.run_event(run_id, 'state_transition', previous=old, next=target, reason=reason)
        if rejected:
            raise ValueError('illegal_transition:' + old + ':' + target)
        return self.store.get_run(run_id)
