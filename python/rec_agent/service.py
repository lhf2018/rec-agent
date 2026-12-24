from __future__ import annotations

from datetime import timedelta

from rec_agent.catalog import Catalog, get_catalog
from rec_agent.config import Settings, get_settings
from rec_agent.engine import RecommendationEngine
from rec_agent.feedback import FeedbackService
from rec_agent.models import (
    CreateTaskRequest,
    FeedbackRequest,
    OpportunityResult,
    RecommendationResult,
    RecommendedMerchant,
    RouteMode,
    TaskStatus,
)
from rec_agent.policy import Policy, rule_rerank, template_reason
from rec_agent.runtime.guard import Guard
from rec_agent.runtime.loop import AgentLoop
from rec_agent.runtime.trace import TraceRecorder
from rec_agent.snapshot import SnapshotBuilder
from rec_agent.store import Store
from rec_agent.timeutil import to_utc_iso, utc_now
from rec_agent.tools import ToolExecutor


class RecommendationService:
    def __init__(
        self,
        catalog: Catalog | None = None,
        store: Store | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.catalog = catalog or get_catalog()
        self.store = store or Store()
        self.policy = Policy(self.settings)
        self.engine = RecommendationEngine(self.catalog, self.settings)
        self.guard = Guard(self.settings, store=self.store)
        from rec_agent.runtime.state import RunRuntime
        self.runtime = RunRuntime(self.store)
        self.tools = ToolExecutor(self.catalog, self.engine, store=self.store, settings=self.settings)
        self.loop = AgentLoop(self.tools, self.guard, self.settings)
        self.snapshots = SnapshotBuilder(self.catalog, self.store, self.settings)
        self.feedback_svc = FeedbackService(self.catalog, self.store, self.settings)
        from rec_agent.behavior import BehaviorService
        from rec_agent.profile import ProfileService
        self.behavior = BehaviorService(self.catalog, self.store, self.settings)
        self.profiles = ProfileService(self.behavior)

    def create_task(self, req: CreateTaskRequest, *, context=None) -> RecommendationResult:
        return self._create_task(req, context=context)

    def _create_task(self, req: CreateTaskRequest, *, context=None) -> RecommendationResult:
        key = f"{req.tenant_id}:{req.user_id}:{req.scene.trigger.value}:{req.scene.scene_id}"
        # Claim once before any side effects. Concurrent retries see a pending result.
        with self.store._conn():
            existing = self.store.get_by_idempotency(key)
            if existing:
                fields = set(RecommendationResult.model_fields)
                return RecommendationResult(**{k: v for k, v in existing.items() if k in fields})
            task_id = self.store.new_task_id()
            pending = RecommendationResult(task_id=task_id, status=TaskStatus.pending).model_dump(mode='json')
            pending['request'] = req.model_dump(mode='json')
            self.store.save_task(task_id, req.tenant_id, req.user_id, key, 'pending', pending)
        started = utc_now()
        deadline_at = (context or {}).get("deadline_at") or started + timedelta(milliseconds=self.settings.task_timeout_ms)
        self.store.create_run(task_id, req.tenant_id, req.user_id, 'recommendation',
                              (context or {}).get('message', 'scene recommendation'), deadline_at,
                              session_id=(context or {}).get('session_id'))
        trace = TraceRecorder(run_id=task_id, runtime=self.runtime)
        trace.set_meta(deadline_at=to_utc_iso(deadline_at))
        scene_key = f"{req.scene.trigger.value}:{req.scene.scene_id}"

        snapshot = self.snapshots.build(req.user_id, now=started, scene_key=scene_key, message=(context or {}).get("message", ""))
        if not snapshot or snapshot.tenant_id != req.tenant_id:
            result = RecommendationResult(
                task_id=task_id,
                status=TaskStatus.failed,
                decision_reason_code="user_not_found",
            )
            self._persist(task_id, req, key, result, trace)
            return result

        if context:
            snapshot.user_initiated = not context.get('proactive', False)
            snapshot.current_message = context.get('message', '')
            snapshot.session_intent = context.get('intent', '')
            snapshot.excluded_merchants = context.get('excluded_merchants', [])
            snapshot.hard.dietary_forbid = list(dict.fromkeys(snapshot.hard.dietary_forbid + context.get('temporary_forbid', [])))
            if context.get('budget_max') is not None:
                snapshot.hard.budget_max = min(snapshot.hard.budget_max if snapshot.hard.budget_max is not None else float('inf'), context['budget_max'])
            if not snapshot.allow_personalized:
                snapshot.preferred_tags = []
                snapshot.long_term_categories = []
                snapshot.frequent_merchants = []
                snapshot.short_term = []
                snapshot.memory_context = [m for m in snapshot.memory_context if m['memory_type'] == 'constraint']
                snapshot.used_memory_ids = [m['memory_id'] for m in self.store.list_memories(req.user_id, req.tenant_id, memory_type='constraint')]
        self.runtime.transition(task_id, 'context_ready', 'snapshot_assembled', phase_data={
            'memory_ids': snapshot.used_memory_ids, 'message': snapshot.current_message,
            'context_sources': ['catalog', 'store', 'personal_memory',
                                'page_visit' if (context or {}).get('page_visit') else
                                'personal_plan' if (context or {}).get('proactive') else 'user_message'],
            'plan_context': (context or {}).get('plan_context'),
            'scene_context': (context or {}).get('scene_context')})
        self.store.run_event(task_id, 'context', memory_ids=snapshot.used_memory_ids,
                             session_id=(context or {}).get('session_id'))
        elig = self.policy.check_eligibility(snapshot, req.scene)
        if not elig.ok:
            result = RecommendationResult(
                task_id=task_id,
                status=TaskStatus.skipped,
                decision_reason_code=elig.reason_code,
                opportunity_result=None,
            )
            self._persist(task_id, req, key, result, trace)
            return result

        opp = self.policy.check_opportunity(snapshot, req.scene)
        trace.set_meta(opportunity_result=opp.result.value)
        self.store.record_opportunity_event(
            req.user_id,
            scene_key=scene_key,
            result=opp.result.value,
            reason_code=opp.reason_code,
            task_id=task_id,
            event_time=to_utc_iso(started),
            meta={
                "trigger": req.scene.trigger.value,
                "channel": req.scene.channel,
                "score": opp.score,
                "features": opp.features,
            },
        )
        if opp.result == OpportunityResult.suppress:
            result = RecommendationResult(
                task_id=task_id,
                status=TaskStatus.suppressed,
                opportunity_result=opp.result,
                decision_reason_code=opp.reason_code,
                metrics={
                    "opportunity_score": opp.score,
                    "opportunity_reason": opp.reason_code,
                },
            )
            self._persist(task_id, req, key, result, trace)
            return result
        if opp.result == OpportunityResult.skip:
            result = RecommendationResult(
                task_id=task_id,
                status=TaskStatus.skipped,
                opportunity_result=opp.result,
                decision_reason_code=opp.reason_code,
                metrics={
                    "opportunity_score": opp.score,
                    "opportunity_reason": opp.reason_code,
                },
            )
            self._persist(task_id, req, key, result, trace)
            return result

        engine_out = self.engine.run(snapshot, req.scene)
        if (context or {}).get('page_visit'):
            from rec_agent.proactive import apply_context
            apply_context(engine_out, context.get('scene_context', {}))
            engine_out.baseline = engine_out.candidates[:self.settings.max_merchants]
        if not engine_out.candidates:
            result = RecommendationResult(
                task_id=task_id,
                status=TaskStatus.empty,
                opportunity_result=opp.result,
                decision_reason_code="no_candidates",
                route_mode=RouteMode.skip,
                metrics={"filter_stats": engine_out.filter_stats},
            )
            self._persist(task_id, req, key, result, trace)
            return result

        budget_ok = self.policy.budget_ok(deadline_at)
        force_mode = None
        use_rule_rerank = self.settings.force_route == "RULE_RERANK"
        if (context or {}).get('page_visit'):
            # A page load is a bounded local recommendation, never an automatic paid model call.
            force_mode = RouteMode.rule_engine
            use_rule_rerank = False
        elif self.settings.force_route and not use_rule_rerank:
            force_mode = RouteMode(self.settings.force_route)
        route = self.policy.route(
            engine_out,
            budget_ok=budget_ok,
            enable_llm=self.settings.enable_llm,
            enable_react=self.settings.enable_react,
            force_mode=force_mode,
        )
        if use_rule_rerank:
            route = type(route)(mode=RouteMode.rule_engine, reason_code="force_rule_rerank")
        trace.set_meta(route_mode=route.mode.value, decision_reason_code=route.reason_code)

        merchants: list[RecommendedMerchant] = []
        status = TaskStatus.succeeded
        source = "rule_engine"
        fallback_reason = None
        model_calls = 0
        self_score: float | None = None

        if route.mode == RouteMode.skip:
            status = TaskStatus.empty
        elif route.mode == RouteMode.fallback:
            merchants = self.guard.baseline_to_recommendations(engine_out.baseline)
            status = TaskStatus.degraded
            source = "ranker_fallback"
            fallback_reason = route.reason_code
            trace.set_meta(fallback_reason=fallback_reason)
        elif use_rule_rerank:
            ranked = rule_rerank(
                engine_out.candidates, snapshot, limit=self.settings.max_merchants
            )
            merchants = self._rule_engine_result(ranked)
            source = "rule_rerank"
            trace.add_step(
                step_index=1,
                decision_reason_code="rule_rerank",
                tool_name=None,
                result_status="ok",
                evidence_ids=[m.evidence_ids[0] for m in merchants if m.evidence_ids],
            )
        elif route.mode == RouteMode.rule_engine:
            merchants = self._rule_engine_result(engine_out.baseline)
            source = "rule_engine"
            trace.add_step(
                step_index=1,
                decision_reason_code="rule_engine_template",
                tool_name=None,
                result_status="ok",
                evidence_ids=[m.evidence_ids[0] for m in merchants if m.evidence_ids],
            )
        elif route.mode in (RouteMode.direct, RouteMode.react):
            agent_out = self.loop.run(
                route.mode,
                snapshot,
                req.scene,
                engine_out.candidates,
                trace=trace,
                deadline_at=deadline_at,
                candidate_set_version=engine_out.candidate_set_version,
                need_compare=engine_out.need_compare,
                need_freshness=engine_out.need_freshness,
                supplement_needed=engine_out.supplement_needed,
                soft_rerank=engine_out.soft_rerank,
            )
            if agent_out.get("fallback_reason") == "deadline_exhausted":
                trace.set_meta(budget_exhausted=True)
            model_calls = agent_out.get("model_calls") or 0
            self_score = agent_out.get("self_score")
            if agent_out.get("ok") and agent_out.get("merchants"):
                merchants = agent_out["merchants"]
                source = "agent"
            elif agent_out.get("ok") and not agent_out.get("merchants"):
                # explicit skip from agent submit
                merchants = []
                status = TaskStatus.empty
                source = "agent"
                fallback_reason = agent_out.get("fallback_reason")
            else:
                merchants = self.guard.baseline_to_recommendations(engine_out.baseline)
                status = TaskStatus.degraded
                source = "ranker_fallback"
                fallback_reason = agent_out.get("fallback_reason") or "agent_failed"
                trace.set_meta(fallback_reason=fallback_reason)
        else:
            merchants = self._rule_engine_result(engine_out.baseline)

        self.runtime.transition(task_id, 'validating', 'validate_result')
        if (context or {}).get('page_visit'):
            self.store.run_event(task_id, 'scene_ranking', scene_context=context.get('scene_context'),
                                 adjustments=[{'merchant_id': c.merchant_id, 'bonus': c.score_details.get('scene_bonus', 0)}
                                              for c in engine_out.candidates])
        # The model cannot override the deterministic learned ranking. Candidate facts
        # and final submissions still pass the existing Guard below.
        if snapshot.learned_personalization and any(c.score_details.get('applied') for c in engine_out.candidates):
            merchants = self._rule_engine_result(engine_out.baseline)
            source = 'personalized_ranker'
            if merchants:
                status = TaskStatus.succeeded
        for merchant in merchants:
            candidate = next((c for c in engine_out.candidates if c.merchant_id == merchant.merchant_id), None)
            if candidate:
                merchant.score_details = candidate.score_details
                if (context or {}).get('page_visit') and candidate.score_details.get('scene_signals'):
                    merchant.reason += '；' + '；'.join(candidate.score_details['scene_signals'])
        for merchant in merchants:
            candidate = next((c for c in engine_out.candidates if c.merchant_id == merchant.merchant_id), None)
            soft = []
            if candidate:
                for m in snapshot.memory_context:
                    if m['memory_type'] != 'preference':
                        continue
                    key, values = m['content']['key'], m['content']['value']
                    if ((key == 'long_term_categories' and candidate.category in values) or
                        (key == 'preferred_tags' and set(candidate.tags) & set(values)) or
                        (key == 'frequent_merchants' and candidate.merchant_id in values)):
                        soft.append(m['memory_id'])
            merchant.memory_ids = list(dict.fromkeys(merchant.memory_ids + snapshot.constraint_memory_ids + soft))
            if merchant.score_details:
                merchant.score_details['ranking_memory_ids'] = soft
                merchant.score_details['explanation_memory_ids'] = [mid for mid in merchant.memory_ids if mid in merchant.reason]
        self.store.run_event(task_id, 'personalization_decision',
            enabled=snapshot.learned_personalization,
            candidates=[{'merchant_id': c.merchant_id, **c.score_details} for c in engine_out.candidates],
            recalled_memory_ids=snapshot.used_memory_ids)
        invalid_memory = [m for m in merchants if not self.guard.validate_memory_refs(m.memory_ids, snapshot)]
        if invalid_memory:
            trace.add_guard({'ok': False, 'errors': ['invalid_memory_reference:' + m.merchant_id for m in invalid_memory]})
            merchants = [m for m in merchants if m not in invalid_memory]
            if not merchants:
                status = TaskStatus.empty
        if merchants and source != "agent":
            evidence = self.guard.build_evidence_index(
                engine_out.candidates,
                candidate_set_version=engine_out.candidate_set_version,
            )
            by_id = {c.merchant_id: c for c in engine_out.candidates}
            allowed = set(by_id) | {p.product_id for c in engine_out.candidates for p in c.products}
            gr = self.guard.validate_submission(
                merchants,
                allowed,
                by_id,
                evidence,
                candidate_set_version=engine_out.candidate_set_version,
                now=utc_now(),
                snapshot=snapshot,
            )
            merchants = gr.merchants
            trace.add_guard({"ok": gr.ok, "errors": gr.errors, "soft_dropped": gr.soft_dropped})
            if not merchants:
                status = TaskStatus.empty
                fallback_reason = fallback_reason or "guard_empty"

        if merchants:
            delivery = self.policy.check_delivery(snapshot, [m.merchant_id for m in merchants])
            if not delivery.ok:
                result = RecommendationResult(
                    task_id=task_id,
                    status=TaskStatus.skipped,
                    route_mode=route.mode,
                    opportunity_result=opp.result,
                    decision_reason_code=delivery.reason_code,
                    merchants=[],
                    metrics={
                        "model_calls": model_calls,
                        "filter_stats": engine_out.filter_stats,
                        "latency_ms": trace.summary()["latency_ms"],
                    },
                )
                self._persist(task_id, req, key, result, trace)
                return result

        # A scheduled delivery and its terminal cached result share one commit.
        # Cancellation and current proactive permissions are checked under this lock.
        with self.store._conn():
            if merchants and (context or {}).get('delivery_gate'):
                rejection = context['delivery_gate'](merchants)
                if rejection:
                    merchants = []
                    status = TaskStatus.skipped
                    fallback_reason = rejection
            if not merchants and fallback_reason in ('plan_paused_or_cancelled', 'delivery_window_expired'):
                trace.set_meta(fallback_reason=fallback_reason)
            if merchants and status in (TaskStatus.succeeded, TaskStatus.degraded):
                by_id = {c.merchant_id: c for c in engine_out.candidates}
                cats = [
                    by_id[m.merchant_id].category
                    for m in merchants
                    if m.merchant_id in by_id
                ]
                self.store.record_delivery(
                    req.user_id,
                    task_id=task_id,
                    merchant_ids=[m.merchant_id for m in merchants],
                    categories=cats,
                    delivered_at=to_utc_iso(started),
                )
                self.store.record_scene_seen(req.user_id, scene_key, seen_at=to_utc_iso(started))

            result = RecommendationResult(
                task_id=task_id,
                status=status,
                route_mode=route.mode,
                opportunity_result=opp.result,
                decision_reason_code=route.reason_code,
                fallback_reason=fallback_reason,
                source=source,
                merchants=merchants,
                self_score=self_score,
                metrics={
                    "model_calls": model_calls,
                    "filter_stats": engine_out.filter_stats,
                    "candidate_set_version": engine_out.candidate_set_version,
                    "intent_conflict": engine_out.intent_conflict,
                    "latency_ms": trace.summary()["latency_ms"],
                    "run_id": trace.run_id,
                    "deadline_at": to_utc_iso(deadline_at),
                    "opportunity_reason": opp.reason_code,
                    "opportunity_score": opp.score,
                    "use_mock_llm": self.settings.use_mock_llm,
                    "personalization_enabled": snapshot.learned_personalization,
                    "personalization_applied": any(c.score_details.get('applied') for c in engine_out.candidates),
                },
            )
            self._persist(task_id, req, key, result, trace)
        return result

    def _rule_engine_result(self, baseline) -> list[RecommendedMerchant]:
        from rec_agent.models import RecommendedProduct

        out: list[RecommendedMerchant] = []
        for c in baseline[: self.settings.max_merchants]:
            if not c.products:
                continue
            p = c.products[0]
            out.append(
                RecommendedMerchant(
                    merchant_id=c.merchant_id,
                    name=c.name,
                    reason=template_reason(c),
                    evidence_ids=[c.evidence_id or f"cand_{c.merchant_id}"],
                    products=[
                        RecommendedProduct(
                            product_id=p.product_id,
                            name=p.name,
                            reason=f"有库存，价格 {int(p.price)} 元",
                            evidence_ids=[f"prod_{p.product_id}"],
                        )
                    ],
                )
            )
        return out

    def _persist(
        self,
        task_id: str,
        req: CreateTaskRequest,
        key: str,
        result: RecommendationResult,
        trace: TraceRecorder,
    ) -> None:
        run = self.store.get_run(task_id)
        if run and run['state'] not in ('completed', 'degraded', 'failed'):
            if run['state'] == 'received' and result.status != TaskStatus.failed:
                self.runtime.transition(task_id, 'context_ready', 'no_context')
            run = self.store.get_run(task_id)
            if run['state'] not in ('received', 'validating'):
                self.runtime.transition(task_id, 'validating', 'finalize')
            final = 'failed' if result.status == TaskStatus.failed else ('degraded' if result.status == TaskStatus.degraded else 'completed')
            self.runtime.transition(task_id, final, result.decision_reason_code or result.status.value,
                                    phase_data={**self.store.get_run(task_id)['phase_data'], 'result': result.model_dump(mode='json')})
        payload = result.model_dump()
        payload["request"] = req.model_dump()
        payload["trace_summary"] = {
            "run_id": trace.run_id,
            "route_mode": trace.route_mode,
            "opportunity_result": trace.opportunity_result,
            "decision_reason_code": trace.decision_reason_code or result.decision_reason_code,
            "fallback_reason": trace.fallback_reason or result.fallback_reason,
            "deadline_at": trace.deadline_at or result.metrics.get("deadline_at"),
            "budget_exhausted": trace.budget_exhausted,
            "model_calls": trace.model_calls or result.metrics.get("model_calls", 0),
            "latency_ms": trace.summary()["latency_ms"],
            "guard_results": trace.guard_results,
        }
        self.store.save_task(task_id, req.tenant_id, req.user_id, key, result.status.value, payload)
        if trace.steps:
            self.store.save_steps(task_id, trace.steps)

    def get_task(self, task_id: str) -> dict | None:
        return self.store.get_task(task_id)

    def get_trace(self, task_id: str) -> dict:
        task = self.store.get_task(task_id)
        steps = self.store.get_steps(task_id)
        return {"task": task, "steps": steps, "trace_summary": (task or {}).get("trace_summary"),
                "run": self.store.get_run(task_id), "events": self.store.run_events(task_id)}

    def feedback(self, task_id: str, body: FeedbackRequest) -> dict:
        return self.feedback_svc.apply(task_id, body)
