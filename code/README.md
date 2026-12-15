# Marketing Campaign Agent

## Setup

The planner uses Google Gemini for evidence-based candidate ranking, creative suggestions, and rationale support. The deterministic allocator and validator remain authoritative for budget, scope, settlement, and secondary-limit constraints.

```bash
py -m pip install -r code/requirements.txt
```

Set `GEMINI_API_KEY` in a root `.env` file using `.env.example` as a template. Never include `.env` in submission archives.
If the hosted model quota is unavailable, set `ORCHESTRATE_LLM_OFFLINE=1` to skip model requests and use the conservative evidence-based allocator; the usage report records skipped calls and evaluator judge verdicts are unavailable.

## Generate output

Run from the repository root:

```bash
py code/main.py
```

This writes `output.csv` at the repository root with 500 scored cases.

Run only the 37 sample cases:

```bash
py code/main.py --sample
```

Completed cases are cached in `code/.case_results/`. Re-running skips finished cases.
Use `--force` to ignore the cache and regenerate all requested plans.
Use `--limit N` to generate only the first N requests for a focused run.

## Tests and evaluator

```bash
py -m pytest code/test_loaders.py code/test_agent.py -q
py code/checker.py
py code/evaluation/main.py --sample
py code/evaluation/main.py
```

The evaluator writes `code/evaluation/evaluation.md` and `code/evaluation/usage_report.md`.

## Model use and nondeterminism

The model may vary candidate ranking and creative recommendations between runs. Code filters out unsettled or ineligible candidates and enforces allocation caps and metric limits; each case is then validated before it is written. The evaluator combines code-only checks with batched Gemini judge reviews. Token use is recorded in `model_usage.jsonl` and summarized in `evaluation/usage_report.md`.

Creative asset inspection hashes and caches media. It sends relevant JPEGs and selected MP4 frames to Gemini alongside supplied copy and video segment metrics. `imageio-ffmpeg` supplies the video frame extractor.
