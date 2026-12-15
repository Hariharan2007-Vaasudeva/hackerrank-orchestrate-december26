import csv
import json
import sys
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = CODE_ROOT.parent
sys.path.insert(0, str(CODE_ROOT))

from loaders import load_requests
from validator import validate_plan


HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def check_output(output_path: Path = None) -> dict:
    output_path = output_path or PROJECT_ROOT / "output.csv"
    errors = []
    with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != HEADER:
            errors.append("header mismatch: {!r}".format(reader.fieldnames))
        rows = list(reader)

    requests = load_requests()
    request_ids = [request["case_id"] for request in requests]
    row_ids = [row["case_id"] for row in rows]
    if len(rows) != 500:
        errors.append("row count is {}, expected 500".format(len(rows)))
    if len(set(row_ids)) != len(row_ids):
        errors.append("duplicate case_id values")
    missing = sorted(set(request_ids) - set(row_ids))
    extra = sorted(set(row_ids) - set(request_ids))
    if missing:
        errors.append("missing case_ids: {}".format(", ".join(missing[:20])))
    if extra:
        errors.append("extra case_ids: {}".format(", ".join(extra[:20])))

    for row in rows:
        case_id = row["case_id"]
        json_fields = [
            "allocations_json",
            "decision_metrics_json",
            "creative_recommendations_json",
            "comparisons_json",
            "evidence_refs_json",
        ]
        for field in json_fields:
            try:
                value = json.loads(row[field])
                if not isinstance(value, list):
                    errors.append("{}:{} is not a JSON array".format(case_id, field))
            except json.JSONDecodeError as exc:
                errors.append("{}:{} invalid JSON: {}".format(case_id, field, exc))

        try:
            plan = {
                "case_id": case_id,
                "allocations_json": json.loads(row["allocations_json"]),
                "unallocated_budget_usd": float(row["unallocated_budget_usd"]),
                "decision_metrics_json": json.loads(row["decision_metrics_json"]),
                "creative_recommendations_json": json.loads(row["creative_recommendations_json"]),
                "comparisons_json": json.loads(row["comparisons_json"]),
                "evidence_refs_json": json.loads(row["evidence_refs_json"]),
                "rationale": row["rationale"],
            }
            validation = validate_plan(case_id, plan)
            if not validation["accepted"]:
                errors.extend(
                    "{}:{}".format(case_id, error)
                    for error in validation["validation_errors"]
                )
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            errors.append("{}:cannot validate row: {}".format(case_id, exc))

    return {"accepted": not errors, "errors": errors, "row_count": len(rows)}


def main() -> int:
    result = check_output()
    if result["accepted"]:
        print("Checker PASS: {} rows".format(result["row_count"]))
        return 0
    print("Checker FAIL:")
    for error in result["errors"][:100]:
        print("- " + error)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
