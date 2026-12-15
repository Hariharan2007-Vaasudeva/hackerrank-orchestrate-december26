import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import run_planner
from tools import submit_plan


def test_three_sample_plans_validate(monkeypatch):
    import agent
    monkeypatch.setattr(agent, "generate_json", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        agent,
        "inspect_creative",
        lambda *args, **kwargs: {"observation": None},
    )
    for case_id in ("case_01", "case_02", "case_03"):
        plan = run_planner(case_id)
        result = submit_plan(plan)
        assert result["accepted"], result["validation_errors"]


def test_requested_test_cost_and_unrelated_creative_are_handled(monkeypatch):
    import agent
    monkeypatch.setattr(
        agent,
        "generate_json",
        lambda *args, **kwargs: {
            "ranked_pairs": [{"ad_id": "ad_139", "scope_id": "scope_328"}],
            "creative_recommendations_json": [{
                "ad_variant_id": "ad_139",
                "element": "text size",
                "proposed_change": "Increase interface text size for mobile readability.",
                "reference": "media/github/example.mp4",
                "source_id": "ad_139",
            }],
            "comparisons_json": [{
                "status": "proposed",
                "comparison_id": None,
                "arms": ["Control", "Treatment"],
                "varied": ["verification-message text"],
                "held_fixed": ["targeting and channel"],
                "decision_rule": "Choose the arm with lower verification failures.",
            }],
        },
    )
    monkeypatch.setattr(
        agent,
        "inspect_creative",
        lambda *args, **kwargs: {"observation": None},
    )

    plan = agent.run_planner("case_637")
    comparison = plan["comparisons_json"][0]

    assert plan["allocations_json"][0]["allocation_usd"] == 120.0
    assert plan["unallocated_budget_usd"] == 30.0
    assert comparison["estimated_cost_usd"] == 50.0
    assert comparison["available_per_arm_usd"] == 15.0
    assert comparison["shortfall_per_arm_usd"] == 10.0
    assert comparison["shortfall_usd"] == 20.0
    assert comparison["fits_budget"] is False
    assert plan["creative_recommendations_json"] == []
