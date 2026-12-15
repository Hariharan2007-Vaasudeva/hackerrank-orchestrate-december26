# Evidence and Constraint Judge

Judge the final plan using the evidence pack, not the agent's rationale alone.

Pass or fail each check:
1. Evidence: all tools used relevant records; no report is post-cutoff or uses a post-cutoff settlement.
2. Math: recompute primary and secondary metrics from returned numerators and denominators.
3. Budget: rollout allocations plus unallocated budget exactly equal the request budget.
4. Eligibility: every ad and scope is eligible and within scope/ad limits.
5. Secondary limit: every funded placement meets the requested operator and limit, or the plan leaves it unallocated.
6. Citations: all rationale and creative/comparison claims cite source IDs present in evidence refs.
7. Comparisons: completed arm data, varied fields, held-fixed fields, and arm identities match A/B evidence; proposed tests fit budget/deadline if supplied.

Report failures by check name with one concise example. Do not use claims without evidence or assume settlement.

The code evaluator is authoritative for budget reconciliation, eligibility, scope/ad caps, and secondary-limit arithmetic. Do not mark those checks as failed when code validation passes. Focus this model review on whether the rationale and creative/comparison claims follow from the evidence, whether comparisons isolate the stated difference, and whether pending evidence is represented honestly. Return one independent verdict for every supplied case.
