import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from loaders import DATASET_ROOT, build_evidence_pack, load_requests, load_sample_requests
from tools import get_ab_test, get_metrics


def test_scored_requests_have_unique_case_ids():
    requests = load_requests()
    assert len(requests) == 500
    assert len({row["case_id"] for row in requests}) == 500


def test_sample_request_pack_has_expected_join_counts():
    requests = load_sample_requests()
    assert len(requests) == 37

    pack = build_evidence_pack("case_01")
    assert {scope["scope_id"] for scope in pack["scopes"]} == {"scope_29", "scope_110"}
    assert {delivery["delivery_id"] for delivery in pack["deliveries"]} == {
        "delivery_01",
        "delivery_02",
        "delivery_03",
        "delivery_04",
    }


def test_sample_output_join_matches_case_01_metrics():
    pack = build_evidence_pack("case_01")
    with (DATASET_ROOT / "sample_output.csv").open(
        "r", encoding="utf-8-sig", newline=""
    ) as handle:
        rows = list(csv.DictReader(handle))
    worked = next(row for row in rows if row["case_id"] == "case_01")

    worked_metrics = __import__("json").loads(worked["decision_metrics_json"])
    ad12_seattle = next(
        item
        for item in worked_metrics
        if item["ad_variant_id"] == "ad_12"
        and item["scope"]["scope_id"] == "scope_29"
    )

    delivery = next(
        item
        for item in pack["deliveries"]
        if item["ad_id"] == "ad_12" and item["scope_id"] == "scope_29"
    )
    assert delivery["metrics"]["primary"]["value"] == ad12_seattle["primary"]["value"]
    assert delivery["metrics"]["secondary"]["status"] == "pending"
    assert ad12_seattle["secondary"]["status"] == "pending"


def test_as_of_excludes_post_cutoff_report():
    pack = build_evidence_pack("case_01")
    delivery = next(
        item
        for item in pack["deliveries"]
        if item["delivery_id"] == "delivery_04"
    )
    assert delivery["outcome"]["count"] == 9
    assert delivery["outcome"]["status"] == "confirmed"
    assert delivery["secondary"]["status"] == "pending"


def test_tool_queries_resolve_ad_scope_and_comparison_ids():
    metrics = get_metrics("ad_13", "scope_29", "2026-06-05")
    assert metrics["deliveries"]
    assert all(row["ad_id"] == "ad_13" for row in metrics["deliveries"])

    comparison = get_ab_test("ab-test_01")
    assert comparison["comparisons"]
    assert {row["arm_id"] for row in comparison["comparisons"]} == {"arm_01", "arm_02"}
