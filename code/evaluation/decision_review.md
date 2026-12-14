# Decision-quality review

## Current run

The regenerated `output.csv` contains 500 data rows, one per request. The expanded evaluator reports **456 PASS, 44 WARN, 0 FAIL**. It checks each plan against the request wording and cutoff-valid input data for supported arithmetic and constraints; PASS is not a causal/statistical validation or a guarantee of a challenge score.

The 44 warnings are explicit unresolved review requirements:

- **30 creative cases:** the request asks for semantic review of a visual, video, or exact scene. This runtime has Pillow but no vision model, OCR engine, or video decoder. It verifies image dimensions and video container headers and can cite supplied video-segment metrics, but it cannot identify what a frame depicts or read text embedded in an image. The agent avoids making those unsupported visual claims.
- **14 test cases:** the request gives a decision deadline but the supplied evidence does not give the test's delivery and reporting duration. Test cost and remaining-budget feasibility are checked; arrival by the deadline remains unknown.

## Reviewed decision examples

- **case_477:** selects the signed $116 `ad_12` booking and projects 18 fulfilled orders; its 7.14% uninstall rate is under the 10% ceiling. The $57 `ad_13` alternative projects 12.
- **case_520:** selects the $123 `ad_13` booking and projects 13 orders, using the latest signed 91-outcome report rather than the superseded 161 snapshot. The $60 `ad_12` booking projects 8.
- **case_532:** applies the $18/$25 signed contribution terms; it selects `ad_11` with estimated $350.60 net contribution for the $125 block.
- **case_626:** applies signed per-order contribution, the $1.25 incentive, whole-order projection, and the full $160 booking cost. It selects `ad_81` at +$109.10 estimated net value; `ad_82` is +$27.00.
- **case_642:** the Spanish variant's bounded secondary range is 0%–2%. The inclusive 2% limit passes at its boundary, and the output includes the bounds and two-misroute tolerance.
- **case_643:** the Spanish variant's range is 1%–3%, so it is withheld. The plan allocates to the English control, whose observed rate is 1/101.
- **case_592:** funds the approved $69 and $78 rollouts; the two $28 test arms cost $56 and fit the $57 remainder. Test timing remains WARN.
- **case_598:** funds $60 and $82 rollouts; the two $20 arms plus $16 setup fee cost $56 and fit the $65 remainder. Test timing remains WARN.

The full source records for these examples are retained in `reviewed_cases_diagnostic.json` at the checkout root. The refreshed evaluator computes objective and constraint checks from all 500 requests; the samples above are an additional manual review, not a separate full human review of every case.

## Remaining challenge limitation

The decision engine and supported checks now handle the known economic, booking, pending-cohort, secondary-limit, test-fee, cutoff, brief-retrieval, and file-inspection gaps. It is still a deterministic local planner and does not make LLM/VLM calls. The challenge warns that deterministic or regex-only systems may score lower; no model runtime or API credentials are configured in this checkout. Semantic creative review across the 30 warned cases remains unresolved, so this package should not be described as guaranteed to pass.
