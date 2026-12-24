"""Owner-bound gateway for conversational tools, separate from candidate queries."""
from rec_agent.memory import MemoryPolicy
from rec_agent.runtime.budget import DeadlineBudget
from rec_agent.runtime.registry import PERSONAL_TOOLS, ToolRegistry


class PersonalToolGateway:
    def __init__(self, service, run_id, user_id, tenant_id, message, evidence_ref, evidence_proposals=None):
        self.service, self.store = service, service.store
        self.run_id, self.user_id, self.tenant_id = run_id, user_id, tenant_id
        self.message, self.evidence_ref = message, evidence_ref
        self.evidence_proposals = evidence_proposals
        self.calls = 0
        self.utility_results = []

    def execute(self, name, args):
        self.calls += 1
        run = self.store.get_run(self.run_id)
        if not run or run['user_id'] != self.user_id or run['tenant_id'] != self.tenant_id:
            return {'ok': False, 'reason': 'run_owner_mismatch'}
        budget = DeadlineBudget(run['deadline_at'], self.service.settings)
        error = ToolRegistry().validate_args(name, args)
        if name not in PERSONAL_TOOLS:
            error = 'tool_not_allowed_in_session'
        if self.calls > self.service.settings.react_max_steps:
            error = 'tool_limit'
        if not budget.allow_tool(self.service.settings.tool_timeout_ms):
            error = 'deadline_exhausted'
        if error:
            self.store.run_event(self.run_id, 'tool_rejected', tool=name, reason=error)
            return {'ok': False, 'reason': error}
        if run['state'] != 'tool_pending':
            self.service.runtime.transition(self.run_id, 'tool_pending', 'tool:' + name)
        from rec_agent.profile_tools import PROFILE_TOOLS, execute_profile
        from rec_agent.assistant_tools import ASSISTANT_TOOLS, MealToolkit
        if name in ASSISTANT_TOOLS:
            session = self.store.get_session(run['session_id'], self.user_id, self.tenant_id)
            result = MealToolkit(self.service, self.user_id, self.tenant_id, session).execute(name, args)
            self.utility_results.append(result)
        elif name in PROFILE_TOOLS:
            try:
                result = execute_profile(self, name, args)
            except (ValueError, PermissionError, TypeError):
                result = {'ok': False, 'reason': 'invalid_profile_operation'}
        elif name == 'search_memory':
            from rec_agent.memory import select_context
            memories = self.store.list_memories(self.user_id, self.tenant_id, **args)
            result = {'ok': True, 'memories': select_context(memories, self.message)}
        elif name == 'propose_memory_update':
            result = MemoryPolicy(self.store).propose(
                self.user_id, self.tenant_id, args, message=self.message,
                evidence_ref=self.evidence_ref, run_id=self.run_id, evidence_proposals=self.evidence_proposals)
        else:
            question = args['question'].strip()
            if not question:
                return {'ok': False, 'reason': 'empty_question'}
            with self.store._conn():
                self.service.runtime.transition(self.run_id, 'awaiting_user', 'clarification_required', pending=[question])
                session = self.store.get_session(run['session_id'], self.user_id, self.tenant_id)
                session['pending_run'] = self.run_id
                self.store.save_session(run['session_id'], self.user_id, self.tenant_id, session)
            result = {'ok': True, 'question': question}
        self.store.run_event(self.run_id, 'tool_result', tool=name, arguments=args, result=result)
        return result
