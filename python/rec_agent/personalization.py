"""Bounded reranking, applied only to already eligible candidates."""
from collections import Counter
from datetime import timedelta

from rec_agent.learning import decisions, price_band, scope_at
from rec_agent.timeutil import to_utc


def rerank(candidates, snapshot, settings, *, now=None):
    for c in candidates:
        c.score_details = dict(applied=False, base_score=c.score, preference_score=0, context_score=0,
            history_affinity=0, novelty_score=0, repetition_penalty=0, diversity_penalty=0, final_score=c.score,
            ranking_preference_ids=[], explanation_evidence_refs=[], recalled_memory_ids=snapshot.used_memory_ids,
            filtering_memory_ids=snapshot.constraint_memory_ids, explanation_memory_ids=[], history_evidence_refs=[])
    if not snapshot.learned_personalization or not settings.enable_personalization:
        return candidates
    now = now or to_utc(snapshot.built_at)
    scope = scope_at(now, settings.learning_utc_offset_minutes)
    history = [e for e in snapshot.behavior_history if e['event_type'] == 'consume' and e.get('learnable', True)
               and now - timedelta(days=7) <= to_utc(e['event_time']) <= now]
    history = [e for e, _ in decisions(history, settings)]
    consumed = Counter(e['merchant_id'] for e in history)
    categories = Counter(e.get('facts', {}).get('category') for e in history)
    shown = {e['merchant_id'] for e in snapshot.behavior_history if e['event_type'] == 'impression'
             and now - timedelta(days=3) <= to_utc(e['event_time']) <= now}
    prefs = [p for p in snapshot.learned_preferences if p['status'] in ('active', 'confirmed')]
    if not prefs and not history:
        return candidates
    repeat = any(p['dimension'] == 'novelty' and p['value'] == 'repeat' and p['confidence'] > .3 for p in prefs)
    explicit_keys = {m['content']['key'] for m in snapshot.memory_context if m['memory_type'] == 'preference'}
    items = []
    for c in candidates:
        matched = []
        for p in prefs:
            if p['context_scope'] and p['context_scope'] != scope:
                continue
            if p['source'] == 'inferred' and ((p['dimension'] == 'category' and 'long_term_categories' in explicit_keys) or
                    (p['dimension'] == 'taste' and 'preferred_tags' in explicit_keys) or
                    (p['dimension'] == 'merchant' and 'frequent_merchants' in explicit_keys)):
                continue
            matches = {'merchant': p['value'] == c.merchant_id, 'category': p['value'] == c.category,
                       'taste': p['value'] in c.tags, 'price_range': p['value'] == price_band(c.avg_price)}
            if matches.get(p['dimension'], False):
                matched.append(p)
        # Use the more specific context instead of summing global and scoped copies.
        unique = {}
        for p in matched:
            key = (p['dimension'], p['value'])
            if key not in unique or p['context_scope']:
                unique[key] = p
        matched = list(unique.values())
        global_sum = sum(p['score'] * p['confidence'] for p in matched if not p['context_scope'])
        scoped_sum = sum(p['score'] * p['confidence'] for p in matched if p['context_scope'])
        clamp = lambda x: max(-settings.personalization_max_boost, min(settings.personalization_max_boost, x))
        preference = clamp(global_sum * 3)
        context = clamp(scoped_sum * 3)
        total = clamp(preference + context)
        if preference + context != total:
            factor = total / (preference + context)
            preference, context = preference * factor, context * factor
        diversity = settings.enable_learned_diversity and bool(history)
        repetition = min(settings.repetition_max_penalty,
                         consumed[c.merchant_id] * .6 + max(0, categories[c.category] - 2) * .2) if diversity else 0
        if repeat:
            repetition *= .25
        exposure_penalty = .25 if diversity and c.merchant_id in shown else 0
        novelty = settings.novelty_max_boost if diversity and c.merchant_id not in consumed and len(candidates) >= 3 else 0
        evidence = list(dict.fromkeys(e for p in matched for e in p['evidence_refs']))
        c.score_details = dict(applied=True, base_score=c.score, preference_score=round(preference, 6),
            context_score=round(context, 6), history_affinity=0, novelty_score=novelty,
            repetition_penalty=repetition + exposure_penalty, diversity_penalty=0,
            final_score=round(c.score + preference + context + novelty - repetition - exposure_penalty, 6),
            ranking_preference_ids=[p['preference_id'] for p in matched], explanation_evidence_refs=evidence,
            recalled_memory_ids=snapshot.used_memory_ids,
            filtering_memory_ids=snapshot.constraint_memory_ids,
            explanation_memory_ids=[], history_evidence_refs=[e['event_id'] for e in history if e['merchant_id'] == c.merchant_id])
        c.score = c.score_details['final_score']
        items.append(c)
    # Greedy category diversity; bounded penalty, no change to eligibility.
    out, used = [], Counter()
    while items:
        penalty = lambda c: min(2, used[c.category]) * settings.diversity_penalty if settings.enable_learned_diversity and prefs else 0
        best = max(items, key=lambda c: (c.score - penalty(c), c.score, c.merchant_id))
        p = penalty(best)
        best.score -= p
        best.score_details.update(diversity_penalty=p, final_score=round(best.score, 6))
        out.append(best)
        used[best.category] += 1
        items.remove(best)
    return out
