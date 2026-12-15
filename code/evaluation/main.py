import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = CODE_ROOT.parent
sys.path.insert(0, str(CODE_ROOT))

from loaders import build_evidence_pack
from validator import validate_plan
from llm import generate_json


TRACE_PATH = CODE_ROOT / "agent_traces.jsonl"
OUTPUT_PATH = CODE_ROOT / "evaluation" / "evaluation.md"
USAGE_PATH = CODE_ROOT / "evaluation" / "usage_report.md"


def evidence_check(pack, trace_rows):
    failures = []
    case_rows = [row for row in trace_rows if row["case_id"] == pack["case_id"]]
    required = {"get_brief", "get_scope_options", "get_metrics"}
    called = {row["tool"] for row in case_rows}
    missing = sorted(required - called)
    if missing:
        failures.append("missing tools: " + ", ".join(missing))

    cutoff = pack["as_of"]
    for delivery in pack["deliveries"]:
        if delivery["delivery_date"] > cutoff:
            failures.append("post-cutoff delivery " + delivery["delivery_id"])
        for field in ("outcome", "secondary"):
            report = delivery[field]
            reported_on = report["reported_on"]
            if reported_on is not None and reported_on > cutoff:
                failures.append("post-cutoff " + field + " for " + delivery["delivery_id"])
    return not failures, failures


def math_check(pack, plan):
    failures = []
    request = pack["request"]
    deliveries = pack["deliveries"]
    for metric in plan["decision_metrics_json"]:
        key = (
            metric["scope"]["scope_id"],
            metric["ad_variant_id"],
        )
        all_matching = [
            delivery for delivery in deliveries
            if (delivery["scope_id"], delivery["ad_id"]) == key
        ]
        matching = [
            delivery for delivery in all_matching
            if delivery["outcome"]["status"] == "confirmed"
            and delivery["outcome"]["count"] is not None
            and delivery["secondary"]["status"] == "confirmed"
            and delivery["secondary"]["denominator"] not in (None, 0)
        ]
        if not matching:
            failures.append("metric references missing delivery {}/{}".format(*key))
            continue

        outcome_count = sum(
            int(delivery["outcome"]["count"])
            if delivery["outcome"]["count"] is not None
            else 0
            for delivery in matching
        )
        spend = sum(float(delivery["spend_usd"]) for delivery in matching)
        if request["objective"] == "cost_per_outcome" and outcome_count not in (None, 0):
            expected = spend / outcome_count
            actual = metric["primary"].get("value")
            if actual is None or abs(float(actual) - expected) > 0.01:
                failures.append("cost-per-outcome mismatch {}/{}".format(*key))
        elif request["objective"] == "max_confirmed_outcomes":
            if metric["primary"].get("value") != outcome_count:
                failures.append("confirmed-outcome mismatch {}/{}".format(*key))

        numerator = sum(
            int(delivery["secondary"]["numerator"])
            if delivery["secondary"]["numerator"] is not None
            else 0
            for delivery in matching
        )
        denominator = sum(
            int(delivery["secondary"]["denominator"])
            if delivery["secondary"]["denominator"] is not None
            else 0
            for delivery in matching
        )
        if denominator:
            expected = numerator * 100.0 / denominator
            actual = metric["secondary"].get("value")
            if actual is None or abs(float(actual) - expected) > 0.01:
                failures.append("secondary-rate mismatch {}/{}".format(*key))
    return not failures, failures


def reasoning_check(pack, plan):
    failures = []
    refs = {ref["source_id"] for ref in plan["evidence_refs_json"] if "source_id" in ref}
    source_ids = set(pack["source_ids"])

    unknown = sorted(refs - source_ids)
    if unknown:
        failures.append("evidence refs outside evidence pack: " + ", ".join(unknown))

    rationale = plan["rationale"]
    if refs and not all(source in rationale for source in refs if source == pack["case_id"]):
        failures.append("rationale omits a case source")

    for item in plan["creative_recommendations_json"]:
        if "source_id" not in item or item["source_id"] not in refs:
            failures.append("creative claim lacks evidence ref")
    for item in plan["comparisons_json"]:
        if item["status"] == "analyzed" and "comparison_id" not in item:
            failures.append("analyzed comparison lacks comparison_id")
    return not failures, failures


def comparison_check(pack, plan):
    failures = []
    recorded = defaultdict(set)
    arm_deliveries = defaultdict(set)
    for test in pack["ab_tests"]:
        recorded[test["comparison_id"]].add(test["arm_id"])
        arm_deliveries[test["comparison_id"]].add(test["delivery_id"])

    for comparison in plan["comparisons_json"]:
        if comparison["status"] != "analyzed":
            continue
        comparison_id = comparison["comparison_id"]
        if comparison_id not in recorded:
            failures.append("unknown analyzed comparison " + str(comparison_id))
            continue
        arms = set(comparison["arms"])
        if not arms.issubset(recorded[comparison_id]):
            failures.append("arm set does not match " + comparison_id)
    return not failures, failures


def load_output_plan(row):
    return {
        "case_id": row["case_id"],
        "allocations_json": json.loads(row["allocations_json"]),
        "unallocated_budget_usd": float(row["unallocated_budget_usd"]),
        "decision_metrics_json": json.loads(row["decision_metrics_json"]),
        "creative_recommendations_json": json.loads(row["creative_recommendations_json"]),
        "comparisons_json": json.loads(row["comparisons_json"]),
        "evidence_refs_json": json.loads(row["evidence_refs_json"]),
        "rationale": row["rationale"],
    }


def judge_context(pack, plan):
    candidate_evidence = []
    for delivery in pack["deliveries"]:
        candidate_evidence.append({
            "delivery_id": delivery["delivery_id"],
            "ad_id": delivery["ad_id"],
            "scope_id": delivery["scope_id"],
            "delivery_date": delivery["delivery_date"],
            "spend_usd": delivery["spend_usd"],
            "outcome": delivery["outcome"],
            "secondary": delivery["secondary"],
            "source_ids": [
                delivery["outcome"].get("report_id"),
                delivery["secondary"].get("report_id"),
            ],
        })
    return {
        "request": pack["request"],
        "as_of": pack["as_of"],
        "eligible_scopes": [
            {
                "scope_id": scope["scope_id"],
                "eligible": scope["eligible"],
                "max_spend_usd": scope["max_spend_usd"],
            }
            for scope in pack["scopes"]
        ],
        "deliveries": candidate_evidence,
        "source_ids": pack["source_ids"],
        "plan": plan,
    }


def _judge_failures_relevant_to_reasoning(items):
    ignored_topics = (
        "budget",
        "eligible",
        "eligibility",
        "scope cap",
        "ad cap",
        "secondary limit",
        "limit arithmetic",
    )
    return [
        str(item) for item in items
        if not any(topic in str(item).lower() for topic in ignored_topics)
    ]


def evaluate(sample=False):
    trace_rows = []
    malformed_trace_lines = 0
    if TRACE_PATH.exists():
        with TRACE_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    try:
                        trace_rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        malformed_trace_lines += 1

    request_path = (
        PROJECT_ROOT / "dataset" / "sample_marketing_requests.csv"
        if sample
        else PROJECT_ROOT / "dataset" / "marketing_requests.csv"
    )
    with request_path.open("r", encoding="utf-8-sig", newline="") as handle:
        requests = list(csv.DictReader(handle))
    with (PROJECT_ROOT / "output.csv").open("r", encoding="utf-8-sig", newline="") as handle:
        output_rows = {row["case_id"]: row for row in csv.DictReader(handle)}

    verdicts = []
    counters = defaultdict(lambda: defaultdict(int))
    failures = defaultdict(list)

    for request in requests:
        case_id = request["case_id"]
        pack = build_evidence_pack(case_id)
        if case_id not in output_rows:
            raise RuntimeError("Missing output plan for evaluator case {}".format(case_id))
        plan = load_output_plan(output_rows[case_id])
        validation = validate_plan(case_id, plan)

        checks = {}
        checks["evidence"], evidence_errors = evidence_check(pack, trace_rows)
        checks["math"], math_errors = math_check(pack, plan)
        checks["constraints"] = validation["accepted"]
        constraint_errors = validation["validation_errors"]
        checks["reasoning"], reasoning_errors = reasoning_check(pack, plan)
        checks["comparisons"], comparison_errors = comparison_check(pack, plan)
        for name, passed in checks.items():
            if isinstance(passed, bool):
                counters[name]["pass" if passed else "fail"] += 1

        case_failures = {
            "evidence": evidence_errors,
            "math": math_errors,
            "constraints": constraint_errors,
            "reasoning": reasoning_errors,
            "comparisons": comparison_errors,
        }
        failed_names = [
            name for name, passed in checks.items()
            if isinstance(passed, bool) and not passed
        ]
        if failed_names:
            failures[", ".join(failed_names)].append(case_id)

        verdicts.append({
            "case_id": case_id,
            "passed": not failed_names,
            "checks": checks,
            "failures": case_failures,
            "_judge_context": {
                **judge_context(pack, plan),
                "code_validation": validation,
            },
        })

    judge_prompt_path = CODE_ROOT / "prompts" / "judge.md"
    judge_instructions = judge_prompt_path.read_text(encoding="utf-8")
    for offset in range(0, len(verdicts), 5):
        batch = verdicts[offset:offset + 5]
        batch_payload = [
            {"case_id": row["case_id"], **row["_judge_context"]}
            for row in batch
        ]
        prompt = (
            judge_instructions
            + "\nEvaluate every case independently using evidence, code validation, and plan. "
              "Focus on whether the rationale, creative claims, and comparisons are supported. "
              "Do not re-litigate budget, scope eligibility, or numeric constraints already "
              "checked by code; do flag unsupported claims. Return JSON with key verdicts: "
              "an array containing exactly one object per supplied case, with case_id, "
              "passed (boolean), and failures (array of concise strings).\nCases:\n"
            + json.dumps(batch_payload, ensure_ascii=False, separators=(",", ":"))
        )
        judge_result = generate_json(
            prompt,
            "judge_verdict",
            "batch_{}".format(batch[0]["case_id"]),
        )
        returned = {
            row.get("case_id"): row
            for row in judge_result.get("verdicts", judge_result.get("_list", []))
            if isinstance(row, dict)
        }
        for verdict in batch:
            row = returned.get(verdict["case_id"])
            if row and isinstance(row.get("passed"), bool):
                failures_list = _judge_failures_relevant_to_reasoning(
                    row.get("failures", [])
                )
                if not row["passed"] and not row.get("failures"):
                    failures_list = ["LLM judge returned failed without a specific finding."]
                semantic_pass = not failures_list
                verdict["checks"]["llm_judge"] = semantic_pass
                counters["llm_judge"]["pass" if semantic_pass else "fail"] += 1
                if not semantic_pass:
                    verdict["failures"]["llm_judge"] = failures_list
                    verdict["passed"] = False
            else:
                verdict["checks"]["llm_judge"] = None
            verdict.pop("_judge_context", None)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        ("# Sample Evaluation" if sample else "# Full Evaluation"),
        "",
        ("Evaluated {} sample cases.".format(len(verdicts))
         if sample else "Evaluated {} scored cases.".format(len(verdicts))),
        "Malformed trace lines skipped: {}.".format(malformed_trace_lines),
        "",
        "## Pass rates",
        "",
        "| Check | Pass | Fail | Unavailable | Pass rate |",
        "|---|---:|---:|---:|---:|",
    ]
    for name in ("evidence", "math", "constraints", "reasoning", "comparisons", "llm_judge"):
        passed = counters[name]["pass"]
        failed = counters[name]["fail"]
        total = passed + failed
        rate = 100.0 * passed / total if total else 0.0
        unavailable = sum(
            1 for verdict in verdicts
            if verdict["checks"].get(name) is None
        )
        rate_label = "{:.1f}%".format(rate) if total else "n/a"
        lines.append("| {} | {} | {} | {} | {} |".format(
            name, passed, failed, unavailable, rate_label
        ))

    lines.extend(["", "## Verdicts", ""])
    for verdict in verdicts:
        status = "PASS" if verdict["passed"] else "FAIL"
        lines.append("### {} — {}".format(verdict["case_id"], status))
        for name, passed in verdict["checks"].items():
            label = (
                "PASS" if passed is True
                else "FAIL" if passed is False
                else "NOT AVAILABLE"
            )
            lines.append("- {}: {}".format(name, label))
        if not verdict["passed"]:
            for name, errors in verdict["failures"].items():
                if errors:
                    lines.append("- {}: {}".format(name, "; ".join(errors)))
        lines.append("")

    with OUTPUT_PATH.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))

    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    usage_path = CODE_ROOT / "model_usage.jsonl"
    usage_rows = []
    if usage_path.exists():
        with usage_path.open("r", encoding="utf-8") as handle:
            usage_rows = [
                json.loads(line) for line in handle
                if line.strip()
            ]
    per_model = defaultdict(lambda: {"calls": 0, "errors": 0, "input": 0, "output": 0})
    for row in usage_rows:
        key = (row.get("provider", "Unknown"), row.get("model", "unknown"))
        per_model[key]["calls"] += 1
        per_model[key]["errors"] += bool(row.get("error"))
        per_model[key]["input"] += int(row.get("input_tokens", 0))
        per_model[key]["output"] += int(row.get("output_tokens", 0))
    total_calls = sum(row["calls"] for row in per_model.values())
    total_errors = sum(row["errors"] for row in per_model.values())
    total_input = sum(row["input"] for row in per_model.values())
    total_output = sum(row["output"] for row in per_model.values())
    total_tokens = total_input + total_output
    request_count = len(verdicts)
    cost_per_million = 0.10
    estimated_cost = total_input / 1_000_000 * cost_per_million + total_output / 1_000_000 * cost_per_million
    lines_usage = [
        "# Usage Report",
        "",
        "Final run size: {} requests.".format(request_count),
        "",
        "The configured hosted provider is Google Gemini. Deterministic code remains the authority for allocations and constraints.",
        "",
        "| Provider | Model | Call attempts | Errors | Input tokens | Output tokens | Total tokens | Estimated cost |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for (provider, model), usage in sorted(per_model.items()):
        calls = usage["calls"]
        input_tokens = usage["input"]
        output_tokens = usage["output"]
        cost = (input_tokens + output_tokens) / 1_000_000 * cost_per_million
        lines_usage.append("| {} | {} | {} | {} | {} | {} | {} | ${:.4f} |".format(
            provider, model, calls, usage["errors"], input_tokens, output_tokens,
            input_tokens + output_tokens, cost
        ))
    lines_usage.extend([
        "| **Overall** | | **{}** | **{}** | **{}** | **{}** | **{}** | **${:.4f}** |".format(
            total_calls, total_errors, total_input, total_output, total_tokens, estimated_cost
        ),
        "",
        "Failed calls are included in call attempts; they contribute no tokens or estimated cost.",
        "",
        "Average per request:",
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Model calls | {:.2f} |".format(total_calls / request_count if request_count else 0),
        "| Input tokens | {:.2f} |".format(total_input / request_count if request_count else 0),
        "| Output tokens | {:.2f} |".format(total_output / request_count if request_count else 0),
        "| Total tokens | {:.2f} |".format(total_tokens / request_count if request_count else 0),
        "| Estimated cost per request | ${:.6f} |".format(
            estimated_cost / request_count if request_count else 0
        ),
        "",
        "Estimated cost assumes a blended $0.10 per million tokens; verify provider billing.",
    ])
    with USAGE_PATH.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines_usage))

    return verdicts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate campaign plans")
    parser.add_argument("--sample", action="store_true", help="Evaluate 37 sample requests")
    args = parser.parse_args()
    evaluate(sample=args.sample)