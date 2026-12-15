import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Optional

from loaders import build_evidence_pack
from tools import get_brief, get_scope_options, get_metrics, get_ab_test, get_video_segments, inspect_creative
from validator import validate_plan
from llm import generate_json


TRACE_PATH = Path(__file__).resolve().parent / "agent_traces.jsonl"


def _tool_log(case_id: str, name: str, arguments: dict, result: dict) -> None:
    if name == "get_metrics":
        result = {
            "case_id": result.get("case_id"),
            "as_of": result.get("as_of"),
            "source_ids": result.get("source_ids", []),
            "delivery_count": len(result.get("deliveries", [])),
            "deliveries": [
                {
                    "delivery_id": row.get("delivery_id"),
                    "ad_id": row.get("ad_id"),
                    "scope_id": row.get("scope_id"),
                    "delivery_date": row.get("delivery_date"),
                    "spend_usd": row.get("spend_usd"),
                    "outcome": row.get("outcome"),
                    "secondary": row.get("secondary"),
                }
                for row in result.get("deliveries", [])[:20]
            ],
        }
    elif name == "get_scope_options":
        result = {
            "scopes": [
                {
                    "scope_id": row.get("scope_id"),
                    "region": row.get("region"),
                    "eligible": row.get("eligible"),
                    "max_spend_usd": row.get("max_spend_usd"),
                }
                for row in result.get("scopes", [])
            ],
            "ad_limits": result.get("ad_limits", []),
            "source_ids": result.get("source_ids", []),
        }
    elif name in ("submit_plan", "submit_plan_repair"):
        submitted = arguments.get("plan", {})
        arguments = {
            "case_id": submitted.get("case_id"),
            "allocation_count": len(submitted.get("allocations_json", [])),
            "evidence_ref_count": len(submitted.get("evidence_refs_json", [])),
        }
    record = {
        "case_id": case_id,
        "tool": name,
        "arguments": arguments,
        "result": result,
        "provider": "Local",
        "model": "deterministic",
        "input_tokens": 0,
        "output_tokens": 0,
    }
    with TRACE_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")


def _operator_pass(operator: str, value: float, limit: float) -> bool:
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    return False


def _best_placement(pack: dict, preferred_order=None) -> list:
    request = pack["request"]
    budget = float(request["budget_usd"])
    objective = request["objective"]
    limit = float(request["secondary_limit_pct"])
    operator = request["secondary_operator"]
    scopes = {scope["scope_id"]: scope for scope in pack["scopes"] if scope.get("eligible") == 1}
    ad_limits = {(limit_row["scope_id"], limit_row["ad_id"]): limit_row for limit_row in pack["ad_limits"]}

    grouped = {}
    for delivery in pack["deliveries"]:
        key = (delivery["scope_id"], delivery["ad_id"])
        grouped.setdefault(key, []).append(delivery)

    candidates = []
    for (scope_id, ad_id), deliveries in grouped.items():
        scope = scopes.get(scope_id)
        if scope is None:
            continue
        settled = [
            delivery for delivery in deliveries
            if delivery["outcome"]["status"] == "confirmed"
            and delivery["outcome"]["count"] is not None
            and delivery["secondary"]["status"] == "confirmed"
            and delivery["secondary"]["denominator"] not in (None, 0)
        ]
        if not settled:
            continue
        spend = sum(float(delivery["spend_usd"]) for delivery in settled)
        count = sum(int(delivery["outcome"]["count"]) for delivery in settled)
        numerator = sum(int(delivery["secondary"]["numerator"]) for delivery in settled)
        denominator = sum(int(delivery["secondary"]["denominator"]) for delivery in settled)
        if denominator <= 0:
            continue
        secondary_value = numerator * 100.0 / denominator
        if not _operator_pass(operator, secondary_value, limit):
            continue

        if objective == "cost_per_outcome" and count > 0:
            rank = spend / count
        elif objective == "max_confirmed_outcomes":
            rank = -count
        elif objective == "net_value":
            unit_value = request["outcome_value_usd"].strip()
            if not unit_value:
                terms = {}
                for term_match in re.finditer(
                    r"\$(\d+(?:\.\d+)?)\s*(?:per qualifying unit\s*)?for\s+(ad_[A-Za-z0-9]+)",
                    request["question"],
                ):
                    terms[term_match.group(2)] = float(term_match.group(1))
                unit_value = terms.get(ad_id)
            else:
                unit_value = float(unit_value)
            rank = -(float(unit_value) * count) if unit_value not in (None, "") else 0
        else:
            rank = 0

        candidates.append({
            "delivery": deliveries[0],
            "history": settled,
            "_rank": rank,
        })

    preferred_order = preferred_order or []
    preferred_rank = {
        (row.get("scope_id"), row.get("ad_id")): index
        for index, row in enumerate(preferred_order)
        if isinstance(row, dict)
    }
    candidates.sort(
        key=lambda row: (
            preferred_rank.get(
                (row["delivery"]["scope_id"], row["delivery"]["ad_id"]),
                len(preferred_rank),
            ),
            row["_rank"],
        )
    )

    allocations = []
    scope_totals = {}
    ad_totals = {}
    remaining = budget
    for candidate in candidates:
        delivery = candidate["delivery"]
        scope_id = delivery["scope_id"]
        ad_id = delivery["ad_id"]
        scope = scopes[scope_id]
        scope_cap = scope.get("max_spend_usd")
        scope_available = budget if scope_cap is None else float(scope_cap)
        scope_available -= scope_totals.get(scope_id, 0)

        ad_limit = ad_limits.get((scope_id, ad_id))
        ad_available = budget
        if ad_limit is not None:
            if ad_limit.get("max_spend_usd") is not None:
                ad_available = min(
                    ad_available,
                    float(ad_limit["max_spend_usd"]) - ad_totals.get((scope_id, ad_id), 0),
                )
            capacity = ad_limit.get("remaining_capacity")
            if capacity is not None:
                if int(capacity) <= 0:
                    ad_available = 0
                else:
                    history = candidate["history"]
                    historical_spend = sum(float(row["spend_usd"]) for row in history)
                    historical_outcomes = sum(int(row["outcome"]["count"]) for row in history)
                    if historical_spend > 0 and historical_outcomes > 0:
                        capacity_spend = (
                            int(capacity) * historical_spend / historical_outcomes
                        )
                        ad_available = min(
                            ad_available,
                            capacity_spend - ad_totals.get((scope_id, ad_id), 0),
                        )

        amount = min(remaining, scope_available, ad_available)
        if amount <= 0:
            continue
        amount = round(amount, 2)
        allocations.append({
            "ad_variant_id": ad_id,
            "scope": {"scope_id": scope_id},
            "allocation_usd": amount,
        })
        scope_totals[scope_id] = scope_totals.get(scope_id, 0) + amount
        ad_totals[(scope_id, ad_id)] = ad_totals.get((scope_id, ad_id), 0) + amount
        remaining = round(remaining - amount, 2)
        if remaining <= 0:
            break

    merged = {}
    for allocation in allocations:
        key = (
            allocation["scope"]["scope_id"],
            allocation["ad_variant_id"],
        )
        if key not in merged:
            merged[key] = {
                "ad_variant_id": key[1],
                "scope": {"scope_id": key[0]},
                "allocation_usd": 0.0,
            }
        merged[key]["allocation_usd"] = round(
            merged[key]["allocation_usd"] + allocation["allocation_usd"],
            2,
        )
    return list(merged.values())


def build_plan(case_id: str) -> dict:
    pack = build_evidence_pack(case_id)
    request = pack["request"]
    budget = float(request["budget_usd"])

    brief = get_brief(case_id)
    _tool_log(case_id, "get_brief", {"case_id": case_id}, brief)
    scopes = get_scope_options(case_id)
    _tool_log(case_id, "get_scope_options", {"case_id": case_id}, scopes)
    metrics = get_metrics(case_id)
    _tool_log(case_id, "get_metrics", {"case_id": case_id}, metrics)
    ab_evidence = get_ab_test(case_id)
    _tool_log(case_id, "get_ab_test", {"case_id": case_id}, ab_evidence)

    llm_result = _plan_with_llm(case_id, pack, brief, scopes, metrics, ab_evidence)
    preferred_order = llm_result.get("ranked_pairs")
    allocations = _best_placement(pack, preferred_order)
    allocated = sum(float(item["allocation_usd"]) for item in allocations)
    unallocated = round(budget - allocated, 2)

    decision_metrics = []
    refs = [{"source_id": case_id, "detail": "{} budget and {} at or as of {}.".format(
        budget, request["objective"], pack["as_of"]
    )}]
    allocated_keys = {
        (item["scope"]["scope_id"], item["ad_variant_id"]) for item in allocations
    }
    for scope_id, ad_id in sorted(allocated_keys):
        all_matching = [
            delivery for delivery in pack["deliveries"]
            if delivery["scope_id"] == scope_id and delivery["ad_id"] == ad_id
        ]
        matching = [
            delivery for delivery in all_matching
            if delivery["outcome"]["status"] == "confirmed"
            and delivery["outcome"]["count"] is not None
            and delivery["secondary"]["status"] == "confirmed"
            and delivery["secondary"]["denominator"] not in (None, 0)
        ]
        if not matching:
            continue
        spend = sum(float(delivery["spend_usd"]) for delivery in matching)
        qualifying = sum(
            int(delivery["outcome"]["count"])
            if delivery["outcome"]["count"] is not None
            else 0
            for delivery in matching
        )
        secondary_numerator = sum(
            int(delivery["secondary"]["numerator"])
            if delivery["secondary"]["numerator"] is not None
            else 0
            for delivery in matching
        )
        secondary_denominator = sum(
            int(delivery["secondary"]["denominator"])
            if delivery["secondary"]["denominator"] is not None
            else 0
            for delivery in matching
        )
        secondary_value = (
            secondary_numerator * 100.0 / secondary_denominator
            if secondary_denominator
            else None
        )
        if request["objective"] == "cost_per_outcome":
            primary_value = spend / qualifying if qualifying else None
        elif request["objective"] == "max_confirmed_outcomes":
            primary_value = qualifying
        elif request["objective"] == "net_value":
            unit_value = request["outcome_value_usd"].strip()
            if unit_value:
                primary_value = qualifying * float(unit_value)
            else:
                terms = {}
                for term_match in re.finditer(
                    r"\$(\d+(?:\.\d+)?)\s*(?:per qualifying unit\s*)?for\s+(ad_[A-Za-z0-9]+)",
                    request["question"],
                ):
                    terms[term_match.group(2)] = float(term_match.group(1))
                primary_value = qualifying * terms[ad_id] if ad_id in terms else None
        else:
            primary_value = spend / qualifying if qualifying else None

        primary_status = (
            "confirmed"
            if len(matching) == len(all_matching)
            else "partial_window"
        )
        secondary_status = (
            "confirmed"
            if len(matching) == len(all_matching)
            else "partial_window"
        )
        meets_limit = (
            _operator_pass(
                request["secondary_operator"],
                float(secondary_value),
                float(request["secondary_limit_pct"]),
            )
            if secondary_status == "confirmed" and secondary_value is not None
            else None
        )

        decision_metrics.append({
            "ad_variant_id": ad_id,
            "scope": {"scope_id": scope_id},
            "spend_usd": spend,
            "qualifying_outcomes": qualifying,
            "primary": {
                "name": request["objective"],
                "value": 0 if qualifying == 0 else (primary_value if primary_value is not None else None),
                "unit": "USD" if request["objective"] in ("cost_per_outcome", "net_value") else "count",
                "status": primary_status,
            },
            "secondary": {
                "name": request["secondary_metric"],
                "value": secondary_value,
                "unit": "percent",
                "status": secondary_status,
                "operator": request["secondary_operator"],
                "limit": float(request["secondary_limit_pct"]),
                "meets_limit": meets_limit,
            },
        })
        for delivery in matching:
            if delivery["outcome"]["report_id"]:
                refs.append({
                    "source_id": delivery["outcome"]["report_id"],
                    "detail": "{} qualifying outcomes for ad {}/scope {}".format(
                        delivery["outcome"]["count"], delivery["ad_id"], delivery["scope_id"]
                    ),
                })
            if delivery["secondary"]["report_id"]:
                refs.append({
                    "source_id": delivery["secondary"]["report_id"],
                    "detail": "{} was {} of {} for ad {}/scope {}".format(
                        request["secondary_metric"],
                        delivery["secondary"]["numerator"],
                        delivery["secondary"]["denominator"],
                        delivery["ad_id"],
                        delivery["scope_id"],
                    ),
                })

    comparisons = []
    for test in comparisons_data(ab_evidence["comparisons"], pack):
        comparisons.append(test)
        for source in test.pop("_source_ids", []):
            if source not in {ref["source_id"] for ref in refs}:
                refs.append({"source_id": source, "detail": "Completed A/B arm evidence."})
    creative = []
    rationale_parts = []
    if allocations:
        rationale_parts.append(
            "Allocate {} confirmed-placement(s) within scope/ad limits; remain under the {}% {} {} secondary limit.".format(
                len(allocations),
                request["secondary_limit_pct"],
                request["secondary_operator"],
                request["secondary_metric"],
            )
        )
    else:
        rationale_parts.append("Leave the budget unallocated because no eligible placement has settled primary and secondary evidence passing the limit.")
    if unallocated > 0:
        rationale_parts.append("The remaining {:.2f} is not supported by eligible settled evidence.".format(unallocated))

    plan = {
        "case_id": case_id,
        "allocations_json": allocations,
        "unallocated_budget_usd": unallocated,
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": creative,
        "comparisons_json": comparisons,
        "evidence_refs_json": refs,
        "rationale": " ".join(rationale_parts) + " Source: " + ", ".join(
            ref["source_id"] for ref in refs
        ),
    }

    model_result = llm_result
    valid_sources = set(pack["source_ids"])
    model_creative = model_result.get("creative_recommendations_json")
    if isinstance(model_creative, list):
        plan["creative_recommendations_json"] = [
            item for item in model_creative
            if isinstance(item, dict)
            and all(key in item for key in (
                "ad_variant_id", "element", "proposed_change", "reference", "source_id"
            ))
            and item.get("source_id") in valid_sources
        ]
        segments_by_id = {
            segment["segment_report_id"]: segment
            for segment in pack["video_segments"]
        }
        for item in plan["creative_recommendations_json"]:
            segment = segments_by_id.get(item["source_id"])
            if segment:
                start = int(segment["segment_start_ms"]) // 1000
                end = int(segment["segment_end_ms"]) // 1000
                item["reference"] = "{:02d}:{:02d}-{:02d}:{:02d}".format(
                    start // 60, start % 60, end // 60, end % 60
                )
    cited_sources = set(model_result.get("evidence_source_ids", []))
    cited_sources.update(
        item["source_id"]
        for item in plan["creative_recommendations_json"]
        if item.get("source_id")
    )
    existing_refs = {ref["source_id"] for ref in refs}
    for source_id in sorted(cited_sources & valid_sources):
        if source_id not in existing_refs:
            refs.append({
                "source_id": source_id,
                "detail": "Source used by model-assisted planning.",
            })
            existing_refs.add(source_id)
    model_comparisons = model_result.get("comparisons_json")
    if isinstance(model_comparisons, list):
        proposed = [
            dict(item) for item in model_comparisons
            if isinstance(item, dict)
            and item.get("status") == "proposed"
            and item.get("comparison_id") is None
        ]
        for comparison in proposed:
            for field in ("arms", "varied", "held_fixed"):
                if isinstance(comparison.get(field), str):
                    comparison[field] = [comparison[field]]
        plan["comparisons_json"].extend(proposed)
    varied_elements = [
        element.casefold()
        for comparison in plan["comparisons_json"]
        if comparison.get("status") == "proposed"
        for element in comparison.get("varied", [])
    ]
    if varied_elements and re.search(
        r"\b(test|experiment)\b", request["question"], re.IGNORECASE
    ):
        plan["creative_recommendations_json"] = [
            item for item in plan["creative_recommendations_json"]
            if any(
                element in (
                    str(item.get("element", ""))
                    + " "
                    + str(item.get("proposed_change", ""))
                ).casefold()
                for element in varied_elements
            )
        ]
    for comparison in plan["comparisons_json"]:
        if (
            comparison.get("status") == "proposed"
            and comparison.get("estimated_cost_usd") is not None
        ):
            comparison["available_for_test_usd"] = unallocated
            comparison["fits_budget"] = (
                float(comparison["estimated_cost_usd"]) <= unallocated
            )
            arm_count = len(comparison.get("arms", []))
            minimum_per_arm = comparison.get("minimum_per_arm_usd")
            if arm_count and minimum_per_arm is not None:
                available_per_arm = unallocated / arm_count
                comparison["available_per_arm_usd"] = round(available_per_arm, 2)
                comparison["shortfall_per_arm_usd"] = round(
                    max(0.0, float(minimum_per_arm) - available_per_arm),
                    2,
                )
    per_arm_price = re.search(
        r"\$\s*(\d+(?:\.\d{1,2})?)\s*(?:-?per[- ]arm|for each arm|each arm)",
        request["question"],
        re.IGNORECASE,
    )
    if per_arm_price:
        for comparison in plan["comparisons_json"]:
            if comparison.get("status") != "proposed":
                continue
            arm_count = len(comparison.get("arms", []))
            if not arm_count:
                continue
            minimum_per_arm = float(per_arm_price.group(1))
            total_test_cost = minimum_per_arm * arm_count
            comparison["minimum_per_arm_usd"] = minimum_per_arm
            comparison["estimated_cost_usd"] = round(total_test_cost, 2)
            comparison["available_for_test_usd"] = unallocated
            comparison["fits_budget"] = total_test_cost <= unallocated
            available_per_arm = unallocated / arm_count
            comparison["available_per_arm_usd"] = round(available_per_arm, 2)
            comparison["shortfall_per_arm_usd"] = round(
                max(0.0, minimum_per_arm - available_per_arm),
                2,
            )
            comparison["shortfall_usd"] = round(
                max(0.0, total_test_cost - unallocated),
                2,
            )
    rationale_parts = []
    for metric in decision_metrics:
        primary = metric["primary"]
        secondary = metric["secondary"]
        scope_id = metric["scope"]["scope_id"]
        meets = secondary["meets_limit"]
        if primary["value"] is None or secondary["value"] is None:
            rationale_parts.append(
                "Ad {} in {} has incomplete evidence and is not represented as a proven pass.".format(
                    metric["ad_variant_id"], scope_id
                )
            )
        else:
            rationale_parts.append(
                "Funded ad {}/{} has primary {} {} and secondary {} {}% ({} the {} {} limit).".format(
                    metric["ad_variant_id"],
                    scope_id,
                    primary["name"],
                    round(float(primary["value"]), 2),
                    secondary["name"],
                    round(float(secondary["value"]), 2),
                    "meets" if meets else "does not meet",
                    secondary["operator"],
                    secondary["limit"],
                )
            )
    if not rationale_parts:
        rationale_parts.append(
            "Leave the budget unallocated because no eligible placement has confirmed primary and secondary evidence that passes the requested limit."
        )
    if unallocated > 0:
        rationale_parts.append(
            "Leave ${:.2f} unallocated because the remaining eligible capacity lacks supported settled evidence or is capped.".format(
                unallocated
            )
        )
    plan["rationale"] = " ".join(rationale_parts) + " Sources: " + ", ".join(
        ref["source_id"] for ref in refs
    )
    return plan


def _plan_with_llm(case_id, pack, brief, scopes, metrics, ab_evidence):
    request = pack["request"]
    eligible_scopes = {
        scope["scope_id"]: scope for scope in scopes.get("scopes", [])
    }
    limits = {
        (limit["scope_id"], limit["ad_id"]): limit["max_spend_usd"]
        for limit in scopes.get("ad_limits", [])
    }
    candidates = []
    for delivery in pack["deliveries"]:
        scope = eligible_scopes.get(delivery["scope_id"])
        if scope is None:
            continue
        secondary = delivery["secondary"]
        numerator = secondary["numerator"]
        denominator = secondary["denominator"]
        secondary_rate = (
            round(numerator * 100.0 / denominator, 3)
            if numerator is not None and denominator
            else None
        )
        ad = delivery.get("ad") or {}
        candidates.append({
            "ad_id": delivery["ad_id"],
            "scope_id": delivery["scope_id"],
            "eligible": bool(scope.get("eligible")),
            "scope_cap_usd": scope.get("max_spend_usd"),
            "ad_cap_usd": limits.get((delivery["scope_id"], delivery["ad_id"])),
            "region": scope.get("region"),
            "audience": scope.get("audience"),
            "channel": scope.get("channel"),
            "copy": ad.get("ad_copy"),
            "cta": ad.get("cta"),
            "spend_usd": delivery["spend_usd"],
            "outcomes": delivery["outcome"]["count"],
            "outcome_status": delivery["outcome"]["status"],
            "outcome_source": delivery["outcome"]["report_id"],
            "secondary_rate_pct": secondary_rate,
            "secondary_status": secondary["status"],
            "secondary_source": secondary["report_id"],
            "primary_value": delivery["metrics"]["primary"]["value"],
        })
    creative_observations = []
    seen_ads = set()
    for allocation in _best_placement(pack)[:2]:
        ad_id = allocation["ad_variant_id"]
        if ad_id in seen_ads:
            continue
        seen_ads.add(ad_id)
        observation = inspect_creative(case_id, ad_id)
        _tool_log(
            case_id,
            "inspect_creative",
            {"case_id": case_id, "ad_variant_id": ad_id},
            observation,
        )
        if observation.get("observation"):
            creative_observations.append(observation)
    context = {
        "request": request,
        "brief": brief.get("brief"),
        "candidate_evidence": candidates,
        "comparisons": ab_evidence.get("comparisons", []),
        "video_segments": pack["video_segments"],
        "creative_inspections": creative_observations,
        "valid_source_ids": pack["source_ids"],
    }
    prompt_path = Path(__file__).resolve().parent / "prompts" / "planner.md"
    prompt = prompt_path.read_text(encoding="utf-8")
    prompt += (
        "\n\nReturn JSON with keys ranked_pairs, creative_recommendations_json, "
        "comparisons_json, rationale, evidence_source_ids. Rank eligible options "
        "according to the objective and supported secondary metric. Leave unsupported "
        "options later. Never infer that pending data has settled. Do not invent claims. "
        "Creative items must each include all required schema fields, including source_id "
        "and reference (use null if not applicable), and source_id must be from valid_source_ids. Only propose "
        "tests that are justified by the request and supplied evidence. When explicit test "
        "prices or a test-result deadline appear in the question, include the required "
        "test cost/feasibility fields. Never treat the client booking deadline as a test "
        "result deadline unless the request says so. The deterministic allocator will "
        "enforce all hard constraints.\nEvidence:\n"
        + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    )
    return generate_json(prompt, "planner_reasoning", case_id)


def comparisons_data(test_rows: list, pack: dict) -> list:
    comparisons = []
    by_comparison = {}
    for row in test_rows:
        by_comparison.setdefault(row["comparison_id"], []).append(row)
    for comparison_id, arms in by_comparison.items():
        arms_names = sorted({row["arm_id"] for row in arms})
        first = arms[0]
        varied = [str(first["changed_element"])] if first["changed_element"] else []
        held_fixed = [
            item.strip()
            for item in str(first["held_fixed"]).split(". ")
            if item.strip()
        ] if first["held_fixed"] else []
        if not held_fixed:
            held_fixed = ["see recorded assignment"]

        findings = []
        deliveries = {delivery["delivery_id"]: delivery for delivery in pack["deliveries"]}
        for row in arms:
            delivery = deliveries.get(row["delivery_id"])
            if delivery:
                spend = delivery["spend_usd"]
                count = delivery["outcome"]["count"]
                cost = round(spend / count, 2) if spend is not None and count not in (None, 0) else None
                secondary = delivery["secondary"]
                secondary_value = delivery["metrics"]["secondary"]["value"]
                if secondary_value is None:
                    secondary_description = "{} ({}; pending or unavailable)".format(
                        delivery["secondary"]["metric"],
                        delivery["secondary"]["status"],
                    )
                else:
                    secondary_description = "{} of {} = {}% {}".format(
                        secondary["numerator"],
                        secondary["denominator"],
                        round(secondary_value, 2),
                        delivery["secondary"]["metric"],
                    )
                objective = pack["request"]["objective"]
                if objective == "max_confirmed_outcomes":
                    primary_description = "{}={} confirmed outcomes".format(
                        objective,
                        count if count is not None else "pending",
                    )
                elif objective == "cost_per_outcome":
                    primary_description = "{}=${} per outcome".format(
                        objective,
                        cost if cost is not None else "pending",
                    )
                else:
                    primary_description = "{}; outcomes={}".format(
                        objective,
                        count if count is not None else "pending",
                    )
                findings.append(
                    "{}: spend ${}; {}; secondary {}.".format(
                        row["arm_id"],
                        spend,
                        primary_description,
                        secondary_description,
                    )
                )
        finding = "; ".join(findings) if findings else "Completed comparison evidence is available."
        comparisons.append({
            "status": "analyzed",
            "comparison_id": comparison_id,
            "arms": arms_names,
            "varied": varied,
            "held_fixed": sorted(set(held_fixed)),
            "finding": finding,
            "_source_ids": [comparison_id],
        })
    return comparisons


def run_planner(case_id: str, repair_pass: bool = True) -> dict:
    plan = build_plan(case_id)
    validation = validate_plan(case_id, plan)
    _tool_log(case_id, "submit_plan", {"plan": plan}, validation)
    if repair_pass and not validation["accepted"]:
        pack = build_evidence_pack(case_id)
        conservative = {
            "case_id": case_id,
            "allocations_json": [],
            "unallocated_budget_usd": float(pack["request"]["budget_usd"]),
            "decision_metrics_json": [],
            "creative_recommendations_json": [],
            "comparisons_json": [],
            "evidence_refs_json": [
                {"source_id": case_id, "detail": "No unsupported allocation was made after validator repair."}
            ],
            "rationale": "Leave the budget unallocated because the initial plan failed validation. Source: " + case_id,
        }
        validation = validate_plan(case_id, conservative)
        _tool_log(case_id, "submit_plan_repair", {"plan": conservative}, validation)
        return conservative
    return plan
