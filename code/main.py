import argparse
import csv
import json
import sys
from pathlib import Path


CODE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = CODE_ROOT.parent
sys.path.insert(0, str(CODE_ROOT))

from agent import run_planner
from loaders import load_requests, load_sample_requests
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
CACHE_DIR = CODE_ROOT / ".case_results"
OUTPUT_PATH = PROJECT_ROOT / "output.csv"


def compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def run(force: bool = False, sample: bool = False, limit: int = None) -> list:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    requests = load_sample_requests() if sample else load_requests()
    if limit is not None:
        requests = requests[:limit]
    plans = []

    for index, request in enumerate(requests, 1):
        case_id = request["case_id"]
        cache_path = CACHE_DIR / "{}.json".format(case_id)
        if cache_path.exists() and not force:
            plan = json.loads(cache_path.read_text(encoding="utf-8"))
        else:
            plan = run_planner(case_id)
            validation = validate_plan(case_id, plan)
            if not validation["accepted"]:
                raise RuntimeError(
                    "{} repair plan remains invalid: {}".format(
                        case_id, validation["validation_errors"]
                    )
                )
            cache_path.write_text(
                json.dumps(plan, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        plans.append(plan)
        if index % 25 == 0 or index == len(requests):
            print("Processed {}/{} cases".format(index, len(requests)), flush=True)

    with OUTPUT_PATH.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADER, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            writer.writerow({
                "case_id": plan["case_id"],
                "allocations_json": compact_json(plan["allocations_json"]),
                "unallocated_budget_usd": plan["unallocated_budget_usd"],
                "decision_metrics_json": compact_json(plan["decision_metrics_json"]),
                "creative_recommendations_json": compact_json(plan["creative_recommendations_json"]),
                "comparisons_json": compact_json(plan["comparisons_json"]),
                "evidence_refs_json": compact_json(plan["evidence_refs_json"]),
                "rationale": plan["rationale"],
            })
    return plans


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate campaign plans")
    parser.add_argument("--sample", action="store_true", help="Generate 37 sample rows")
    parser.add_argument("--force", action="store_true", help="Ignore resumable case cache")
    parser.add_argument("--limit", type=int, default=None, help="Generate only the first N requests")
    args = parser.parse_args()
    plans = run(force=args.force, sample=args.sample, limit=args.limit)
    print("Wrote {} plans to {}".format(len(plans), OUTPUT_PATH))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
