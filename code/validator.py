from typing import Dict, List

from loaders import build_evidence_pack


def _operator_pass(operator: str, value: float, limit: float) -> bool:
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    if operator == "==":
        return value == limit
    return False


def validate_plan(case_id: str, plan: dict) -> dict:
    errors: List[str] = []
    pack = build_evidence_pack(case_id)
    request = pack["request"]

    allocations = plan.get("allocations_json")
    if not isinstance(allocations, list):
        errors.append("allocations_json must be an array")
        allocations = []

    try:
        unallocated = float(plan["unallocated_budget_usd"])
    except (KeyError, TypeError, ValueError):
        unallocated = -1
        errors.append("unallocated_budget_usd must be numeric")

    budget = float(request["budget_usd"])
    allocated_total = sum(
        float(item.get("allocation_usd", 0)) for item in allocations
    )
    if abs(allocated_total + unallocated - budget) > 0.01:
        errors.append(
            "budget reconciliation failed: {:.2f} allocated + {:.2f} unallocated != {:.2f}".format(
                allocated_total, unallocated, budget
            )
        )

    scopes = {scope["scope_id"]: scope for scope in pack["scopes"]}
    deliveries = {}
    for delivery in pack["deliveries"]:
        deliveries.setdefault(
            (delivery["scope_id"], delivery["ad_id"]), []
        ).append(delivery)
    ad_limits = {(limit["scope_id"], limit["ad_id"]): limit for limit in pack["ad_limits"]}

    scope_totals: Dict[str, float] = {}
    ad_totals: Dict[str, float] = {}
    for allocation in allocations:
        ad_id = allocation.get("ad_variant_id")
        scope = allocation.get("scope", {})
        scope_id = scope.get("scope_id") if isinstance(scope, dict) else None
        amount = float(allocation.get("allocation_usd", 0))
        if amount <= 0:
            errors.append("allocation for {}/{} must be positive".format(ad_id, scope_id))

        scope_row = scopes.get(scope_id)
        if scope_row is None:
            errors.append("unknown scope_id {}".format(scope_id))
        elif scope_row.get("eligible") != 1:
            errors.append("ineligible scope_id {}".format(scope_id))
        if (scope_id, ad_id) not in deliveries:
            errors.append("ad/scope pair not found: {}/{}".format(ad_id, scope_id))

        scope_totals[scope_id] = scope_totals.get(scope_id, 0) + amount
        ad_totals[(scope_id, ad_id)] = ad_totals.get((scope_id, ad_id), 0) + amount

        if scope_row is not None:
            cap = scope_row.get("max_spend_usd")
            if cap is not None and scope_totals[scope_id] > float(cap) + 0.01:
                errors.append(
                    "scope cap exceeded for {}: {:.2f} > {:.2f}".format(
                        scope_id, scope_totals[scope_id], float(cap)
                    )
                )

        ad_limit = ad_limits.get((scope_id, ad_id))
        if ad_limit is not None:
            cap = ad_limit.get("max_spend_usd")
            if cap is not None and ad_totals[(scope_id, ad_id)] > float(cap) + 0.01:
                errors.append(
                    "ad limit exceeded for {}/{}: {:.2f} > {:.2f}".format(
                        ad_id, scope_id, ad_totals[(scope_id, ad_id)], float(cap)
                    )
                )
            capacity = ad_limit.get("remaining_capacity")
            if capacity is not None:
                if int(capacity) <= 0:
                    errors.append("ad fulfillment capacity is exhausted for {}/{}".format(ad_id, scope_id))
                else:
                    history = [
                        row for row in pack["deliveries"]
                        if row["scope_id"] == scope_id
                        and row["ad_id"] == ad_id
                        and row["outcome"]["status"] == "confirmed"
                        and row["outcome"]["count"] is not None
                    ]
                    historical_spend = sum(float(row["spend_usd"]) for row in history)
                    historical_outcomes = sum(int(row["outcome"]["count"]) for row in history)
                    if historical_spend > 0 and historical_outcomes > 0:
                        expected_fulfillment = (
                            ad_totals[(scope_id, ad_id)]
                            * historical_outcomes / historical_spend
                        )
                        if expected_fulfillment > int(capacity) + 0.01:
                            errors.append(
                                "estimated fulfillment capacity exceeded for {}/{}: {:.2f} > {}".format(
                                    ad_id,
                                    scope_id,
                                    expected_fulfillment,
                                    int(capacity),
                                )
                            )

        matching = deliveries.get((scope_id, ad_id), [])
        settled = [
            row for row in matching
            if row["outcome"]["status"] == "confirmed"
            and row["outcome"]["count"] is not None
            and row["secondary"]["status"] == "confirmed"
            and row["secondary"]["denominator"] not in (None, 0)
        ]
        if not settled:
            errors.append(
                "funded {}/{} has no settled primary/secondary evidence".format(
                    ad_id, scope_id
                )
            )
        else:
            numerator = sum(int(row["secondary"]["numerator"]) for row in settled)
            denominator = sum(int(row["secondary"]["denominator"]) for row in settled)
            value = numerator * 100.0 / denominator
            limit = float(request["secondary_limit_pct"])
            if not _operator_pass(request["secondary_operator"], value, limit):
                errors.append(
                    "funded {}/{} fails secondary limit: {:.2f} {} {:.2f}".format(
                        ad_id,
                        scope_id,
                        value,
                        request["secondary_operator"],
                        limit,
                    )
                )

    refs = plan.get("evidence_refs_json")
    if not isinstance(refs, list):
        errors.append("evidence_refs_json must be an array")
        refs = []
    source_ids = set(pack["source_ids"])
    cited_ids = set()
    for ref in refs:
        if not isinstance(ref, dict) or not ref.get("source_id") or not ref.get("detail"):
            errors.append("each evidence ref must contain source_id")
        elif ref["source_id"] not in source_ids:
            errors.append("unknown citation source_id {}".format(ref["source_id"]))
        else:
            cited_ids.add(ref["source_id"])

    for field in (
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
    ):
        if not isinstance(plan.get(field), list):
            errors.append("{} must be an array".format(field))
        elif any(not isinstance(item, dict) for item in plan[field]):
            errors.append("{} must contain only objects".format(field))

    for metric in plan.get("decision_metrics_json", []):
        if not isinstance(metric, dict):
            continue
        if not metric.get("ad_variant_id") or not isinstance(metric.get("scope"), dict):
            errors.append("decision metric requires ad_variant_id and scope")
            continue
        if not isinstance(metric.get("primary"), dict) or not isinstance(metric.get("secondary"), dict):
            errors.append("decision metric requires primary and secondary objects")
            continue
        primary = metric["primary"]
        secondary = metric["secondary"]
        if primary.get("status") not in ("confirmed", "pending", "unavailable", "partial_window", "projected"):
            errors.append("invalid primary metric status")
        if secondary.get("status") not in ("confirmed", "pending", "unavailable", "partial_window", "projected"):
            errors.append("invalid secondary metric status")
        if secondary.get("meets_limit") not in (True, False, None):
            errors.append("secondary meets_limit must be true, false, or null")

    for creative in plan.get("creative_recommendations_json", []):
        if not isinstance(creative, dict):
            continue
        for field in ("ad_variant_id", "element", "proposed_change", "reference", "source_id"):
            if field not in creative:
                errors.append("creative recommendation missing {}".format(field))
        source_id = creative.get("source_id")
        if source_id and source_id not in cited_ids:
            errors.append("creative source_id is not cited in evidence_refs_json")

    for comparison in plan.get("comparisons_json", []):
        if not isinstance(comparison, dict):
            continue
        if comparison.get("status") not in ("analyzed", "proposed"):
            errors.append("comparison status must be analyzed or proposed")
        for field in ("arms", "varied", "held_fixed"):
            if not isinstance(comparison.get(field), list) or not all(
                isinstance(value, str) for value in comparison.get(field, [])
            ):
                errors.append("comparison {} must be a list of strings".format(field))
        if comparison.get("status") == "analyzed":
            comparison_id = comparison.get("comparison_id")
            if not comparison_id or comparison_id not in cited_ids:
                errors.append("analyzed comparison must cite its comparison_id")
        elif not comparison.get("decision_rule"):
            errors.append("proposed comparison requires a decision_rule")

    if not isinstance(plan.get("rationale"), str) or not plan["rationale"].strip():
        errors.append("rationale must be a non-empty string")

    return {"accepted": not errors, "validation_errors": errors}
