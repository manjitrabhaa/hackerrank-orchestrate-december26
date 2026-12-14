# Campaign Orchestrator

## Reproduce

Place the supplied `dataset/` directory beside `code/` at the repository root. Install the optional image property reader, then run the agent and evaluator:

```bash
python3 -m pip install -r requirements.txt
python3 code/main.py
python3 code/evaluation/main.py
```

The agent reads all 500 scored requests, the SQLite performance, outcome, secondary, scope, ad-limit, A/B and video-segment records, and the campaign briefs. It applies each request's `as_of` cutoff to both report and effective dates. It reads local creative files to verify their presence; it decodes image dimensions when Pillow is installed and records MP4 container headers. It uses observed copy, CTA text and video-segment metrics without inventing visual details.

The planner calculates same-cohort cost per outcome, request-specified signed unit economics, projected fixed bookings, pending-cohort best/worst bounds, and test media plus setup costs. It leaves unsupported options unallocated, applies eligibility and spend caps, and cites records in the output.

## Evaluation

`code/evaluation/main.py` checks exact schema and case coverage, recomputes metrics from latest cutoff-valid records, validates budget and scope/ad caps, checks positive net value, verifies explicit booking projections and pending-cohort bounds, and checks priced test feasibility. It writes one verdict per case to `code/evaluation/evaluation.md`.

## Runtime and limitations

The run is deterministic and makes no external model calls. Token and model costs are therefore zero. Pillow is used only for image properties and is optional at runtime.

This environment has no vision model or video-frame decoder. The agent cannot semantically interpret image scenes, read creative text from pixels, or inspect video frames. Requests requiring that review are explicitly warned in the evaluation report. The evaluator also flags test requests whose delivery/reporting duration is unavailable, since deadline feasibility cannot be established from the supplied records. This remains a challenge-scoring limitation; see `evaluation/decision_review.md`.
