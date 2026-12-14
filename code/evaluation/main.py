"""Structural and decision-rule evaluation for the generated campaign plans."""
import csv
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "dataset"
OUTPUT_CSV = ROOT / "output.csv"
EVAL_MD = ROOT / "code" / "evaluation" / "evaluation.md"
FIELDS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def date(value):
	return datetime.strptime(value, "%Y-%m-%d")


def table(db, name):
	con = sqlite3.connect(DATASET / db)
	con.row_factory = sqlite3.Row
	try:
		return [dict(r) for r in con.execute(f"SELECT * FROM {name}")]
	finally:
		con.close()


def load_csv(path):
	with open(path, newline="", encoding="utf-8") as f:
		return list(csv.DictReader(f))


def per_arm_cost(text):
	for p in [r"\$(\d+(?:\.\d+)?)\s+per\s+arm", r"at least\s+\$(\d+(?:\.\d+)?)\s+of media per arm"]:
		m = re.search(p, text, re.I)
		if m:
			return float(m.group(1))
	return None


def setup_fee(text):
	m = re.search(r"one[- ]time\s+\$(\d+(?:\.\d+)?)\s+(?:setup|setup and trafficking)\s+fee", text, re.I)
	return float(m.group(1)) if m else 0.0


def evaluate():
	requests = load_csv(DATASET / "marketing_requests.csv")
	with open(OUTPUT_CSV, newline="", encoding="utf-8") as f:
		reader = csv.DictReader(f)
		output_header = reader.fieldnames
		outputs = list(reader)
	scopes = table("case_scopes.sqlite", "case_scopes")
	limits = table("ad_limits.sqlite", "ad_limits")
	deliveries = table("delivery_report.sqlite", "delivery_report")
	outcomes = table("outcome_reports.sqlite", "outcome_reports")
	secondaries = table("secondary_reports.sqlite", "secondary_reports")
	request_by_case = {r["case_id"]: r for r in requests}
	output_counts = Counter(r["case_id"] for r in outputs)
	scope_by_case = {(r["case_id"], r["scope_id"]): r for r in scopes if r["case_id"]}
	limits_by_pair = defaultdict(list)
	for row in limits:
		limits_by_pair[(row["scope_id"], row["ad_id"])].append(row)
	deliveries_by_pair = defaultdict(list)
	delivery_by_id = {}
	for delivery in deliveries:
		deliveries_by_pair[(delivery["scope_id"], delivery["ad_id"])].append(delivery)
		delivery_by_id[delivery["delivery_id"]] = delivery
	outcomes_by_delivery = defaultdict(list)
	for report in outcomes:
		outcomes_by_delivery[report["delivery_id"]].append(report)
	secondary_by_delivery = defaultdict(list)
	for report in secondaries:
		secondary_by_delivery[report["delivery_id"]].append(report)

	verdicts = []
	for row in outputs:
		cid = row.get("case_id", "")
		req = request_by_case.get(cid)
		if req is None:
			verdicts.append((cid or "<blank>", "FAIL", ["case ID is not in the scored request file"]))
			continue
		notes = []
		status = "PASS"
		as_of = date(req["as_of"])
		budget = float(req["budget_usd"])
		try:
			allocations = json.loads(row["allocations_json"])
			metrics = json.loads(row["decision_metrics_json"])
			creative = json.loads(row["creative_recommendations_json"])
			comparisons = json.loads(row["comparisons_json"])
			evidence = json.loads(row["evidence_refs_json"])
			unallocated = float(row["unallocated_budget_usd"])
			assert all(isinstance(v, list) for v in (allocations, metrics, creative, comparisons, evidence))
			assert all(isinstance(x, dict) for x in allocations + metrics + creative + comparisons + evidence)
		except Exception as exc:
			verdicts.append((cid, "FAIL", [f"invalid required JSON/numeric fields: {exc}"]))
			continue

		metric_by_option = {(m.get("scope", {}).get("scope_id"), m.get("ad_variant_id")): m for m in metrics}
		for m in metrics:
			sid, ad = m.get("scope", {}).get("scope_id"), m.get("ad_variant_id")
			option_deliveries = [d for d in deliveries_by_pair.get((sid, ad), []) if date(d["delivery_date"]) <= as_of]
			if not option_deliveries:
				case_failures = []
				case_failures.append(f"decision metric {ad}/{sid} has no delivery by cutoff")
				status = "FAIL"
				notes.extend(case_failures)
				continue
			spend = sum(float(d["spend_usd"]) for d in option_deliveries)
			count = 0
			any_count = False
			pending_count = False
			selected_outcome_ids = []
			for delivery in option_deliveries:
				rows_for_delivery = [x for x in outcomes_by_delivery[delivery["delivery_id"]]
								 if x["event"] == req["success_event"] and date(x["reported_on"]) <= as_of]
				if rows_for_delivery:
					latest = max(rows_for_delivery, key=lambda x: date(x["reported_on"]))
					selected_outcome_ids.append(latest["report_id"])
					if latest.get("count") is not None:
						count += int(latest["count"]); any_count = True
					elif latest.get("settles_on") and date(latest["settles_on"]) > as_of:
						pending_count = True
			if abs(float(m.get("spend_usd", 0)) - spend) > 0.02:
				case_failures = [f"decision metric {ad}/{sid} spend is not recomputed from cutoff-eligible deliveries"]
				status = "FAIL"; notes.extend(case_failures)
			if m.get("qualifying_outcomes") != (count if any_count else None):
				case_failures = [f"decision metric {ad}/{sid} outcome count differs from latest cutoff reports"]
				status = "FAIL"; notes.extend(case_failures)
			primary = m.get("primary", {})
			question = req["question"]
			if req["objective"] == "cost_per_outcome" and any_count and count > 0:
				expected = round(spend / count, 2)
				if primary.get("value") is None or abs(float(primary["value"]) - expected) > 0.02:
					status = "FAIL"; notes.append(f"{ad}/{sid} cost per outcome does not match same-cohort spend and outcomes")
			elif req["objective"] == "max_confirmed_outcomes" and any_count:
				expected = float(count)
				if re.search(r"project(?:ed|ion)?\s+(?:whole\s+)?(?:qualifying\s+)?outcomes?|round.*projected", question, re.I):
					booking = m.get("booking_amount_usd")
					if booking is not None and spend > 0:
						expected = float(math.floor(float(booking) * count / spend))
				if primary.get("value") is None or abs(float(primary["value"]) - expected) > 0.02:
					status = "FAIL"; notes.append(f"{ad}/{sid} primary outcome count/projection is inconsistent with request formula")
			elif req["objective"] == "net_value" and any_count:
				unit = float(req["outcome_value_usd"]) if req.get("outcome_value_usd") else None
				valid_limits = [l for l in limits_by_pair.get((sid, ad), [])
								if date(l["effective_on"]) <= as_of and date(l["reported_on"]) <= as_of]
				if valid_limits:
					current_limit = max(valid_limits, key=lambda l: (date(l["effective_on"]), date(l["reported_on"])))
					mterm = re.search(r"contribution\s+is\s+\$(\d+(?:\.\d+)?)\s+per\s+qualifying", current_limit.get("reason", ""), re.I)
					if mterm:
						unit = float(mterm.group(1))
				qterms = list(re.finditer(r"\$(\d+(?:\.\d+)?)\s+(?:per\s+(?:qualifying\s+)?(?:unit|order)\s+)?for\s+(ad_\d+)\b", question, re.I))
				qterm = next((x for x in qterms if x.group(2) == ad), None)
				if qterm:
					unit = float(qterm.group(1))
				if unit is None:
					if primary.get("value") is not None:
						status = "FAIL"; notes.append(f"{ad}/{sid} net value is reported without a request or signed contribution value")
				else:
					incentive = float(req.get("incentive_cost_usd") or 0)
					explicit = bool(re.search(r"project(?:ed|ion)?\s+(?:whole\s+)?(?:qualifying\s+)?outcomes?|round.*projected", question, re.I))
					booking = m.get("booking_amount_usd")
					scope_cap = scope_by_case.get((cid, sid), {}).get("max_spend_usd")
					amount = (float(booking) if booking is not None and explicit else
							 min(budget, float(scope_cap) if scope_cap is not None else budget))
					if valid_limits and current_limit.get("max_spend_usd") is not None:
						amount = min(amount, float(current_limit["max_spend_usd"]))
					projected = amount * count / spend if spend else 0
					if explicit:
						projected = math.floor(projected)
					expected_net = round(projected * (unit - incentive) - amount, 2)
					if primary.get("value") is None or abs(float(primary["value"]) - expected_net) > 0.03:
						status = "FAIL"; notes.append(f"{ad}/{sid} net value does not follow signed value, incentive, projection, and planned spend")
			secondary = m.get("secondary", {})
			sec_rows = []
			pending_sec = False
			for delivery in option_deliveries:
				reports = [x for x in secondary_by_delivery[delivery["delivery_id"]]
						   if x["metric"] == req["secondary_metric"] and date(x["reported_on"]) <= as_of]
				if reports:
					latest = max(reports, key=lambda x: date(x["reported_on"]))
					sec_rows.append(latest)
					if latest.get("numerator") is None and latest.get("settles_on") and date(latest["settles_on"]) > as_of:
						pending_sec = True
			if pending_sec:
				cohort = re.search(r"records?\s+(\d+)\s+misroutes?\s+among\s+(?:the\s+)?(\d+).*?(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:are\s+)?unresolved.*?fixed\s+(\d+)[- ]checkout cohort", question, re.I)
				if secondary.get("bounds"):
					b = secondary["bounds"]
					if cohort:
						words = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
								 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
						known = int(cohort.group(1)); adjudicated = int(cohort.group(2))
						unresolved = int(cohort.group(3)) if cohort.group(3).isdigit() else words[cohort.group(3).casefold()]
						denominator = int(cohort.group(4)); limit_pct = float(secondary.get("limit"))
						allowed = max(0, math.floor(limit_pct * denominator / 100.0 + 1e-9) - known)
						best = round(100 * known / denominator, 4); worst = round(100 * (known + unresolved) / denominator, 4)
						if (b.get("known_misroutes") != known or b.get("unresolved_count") != unresolved or
							b.get("fixed_denominator") != denominator or b.get("max_additional_misroutes_tolerated") != allowed or
							b.get("best_case_rate_pct") != best or b.get("worst_case_rate_pct") != worst):
							status = "FAIL"; notes.append(f"{ad}/{sid} unresolved-cohort bounds do not recalculate from request wording")
						if adjudicated + unresolved != denominator:
							status = "FAIL"; notes.append(f"{ad}/{sid} adjudicated and unresolved counts do not reconcile to fixed cohort")
					if b.get("worst_case_rate_pct", math.inf) > float(secondary.get("limit", -math.inf)) and secondary.get("meets_limit") is True:
						status = "FAIL"; notes.append(f"{ad}/{sid} pending cohort is marked passing despite worst case exceeding limit")
					if b.get("worst_case_rate_pct") != secondary.get("value"):
						status = "FAIL"; notes.append(f"{ad}/{sid} pending bound does not match reported secondary value")
				elif cohort or secondary.get("meets_limit") is True:
					status = "FAIL"; notes.append(f"{ad}/{sid} pending secondary data is used without the required bounded-cohort calculation")
			elif sec_rows and all(x.get("numerator") is not None and x.get("denominator") for x in sec_rows):
				num = sum(int(x["numerator"]) for x in sec_rows); den = sum(int(x["denominator"]) for x in sec_rows)
				expected_rate = round(100 * num / den, 2)
				if secondary.get("value") is None or abs(float(secondary["value"]) - expected_rate) > 0.02:
					status = "FAIL"; notes.append(f"{ad}/{sid} secondary rate does not match latest numerator/denominator evidence")
		allocated = 0.0
		allocation_pairs = set()
		case_failures = []
		for a in allocations:
			try:
				ad = a["ad_variant_id"]
				sid = a["scope"]["scope_id"]
				amount = float(a["allocation_usd"])
			except Exception:
				case_failures.append("allocation object missing required fields")
				continue
			allocated += amount
			allocation_pairs.add((sid, ad))
			scope = scope_by_case.get((cid, sid))
			if not scope:
				case_failures.append(f"allocation references unknown scope {sid}")
				continue
			if int(scope.get("eligible") or 0) != 1:
				case_failures.append(f"allocation uses ineligible scope {sid}")
			cap = float(scope["max_spend_usd"]) if scope.get("max_spend_usd") is not None else budget
			valid_limits = [l for l in limits_by_pair.get((sid, ad), [])
							if date(l["effective_on"]) <= as_of and date(l["reported_on"]) <= as_of]
			if valid_limits:
				latest = max(valid_limits, key=lambda l: (date(l["effective_on"]), date(l["reported_on"])))
				if latest.get("max_spend_usd") is not None:
					cap = min(cap, float(latest["max_spend_usd"]))
			if amount <= 0 or amount - cap > 1e-6:
				case_failures.append(f"allocation ${amount:.2f} violates cap ${cap:.2f} for {ad}/{sid}")
			metric = metric_by_option.get((sid, ad))
			if metric is None:
				case_failures.append(f"allocation {ad}/{sid} has no supporting decision metric")
				continue
			secondary = metric.get("secondary", {})
			if secondary.get("meets_limit") is not True:
				case_failures.append(f"allocation {ad}/{sid} lacks a confirmed or bounded passing secondary check")
			bounds = secondary.get("bounds")
			if bounds and secondary.get("operator") == "<=" and bounds.get("worst_case_rate_pct", math.inf) > float(secondary.get("limit", -math.inf)):
				case_failures.append(f"allocation {ad}/{sid} breaches worst-case secondary limit")
			primary = metric.get("primary", {})
			if req["objective"] == "net_value" and (primary.get("value") is None or float(primary["value"]) <= 0):
				case_failures.append(f"allocation {ad}/{sid} has no positive supported net value")

		if allocated - budget > 1e-6:
			case_failures.append("allocated total exceeds the request budget")
		if abs((budget - allocated) - unallocated) > 0.05:
			case_failures.append("unallocated budget does not reconcile to allocation total")

		question = req["question"]
		fixed_choice = bool(re.search(r"book at most one (?:complete )?block|reservations are full[- ]budget alternatives|at most one complete block|one fixed booking", question, re.I))
		if fixed_choice and len(allocations) > 1:
			case_failures.append("request allows at most one indivisible booking but multiple allocations were made")
		if fixed_choice:
			for a in allocations:
				m = metric_by_option.get((a.get("scope", {}).get("scope_id"), a.get("ad_variant_id")), {})
				block = m.get("booking_amount_usd")
				if block is None or abs(float(a.get("allocation_usd", 0)) - float(block)) > 0.01:
					case_failures.append("fixed booking allocation does not equal its signed block price")

		if req["objective"] == "net_value" and re.search(r"leave (?:the )?budget unallocated if neither.*positive|positive net value", question, re.I):
			if allocations and not any(float(m.get("primary", {}).get("value") or 0) > 0 for m in metrics):
				case_failures.append("funded despite no positive net-value option")

		if re.search(r"test|a/b|experiment|comparison", question, re.I):
			arm = per_arm_cost(question)
			if arm is not None:
				needed = 2 * arm + setup_fee(question)
				proposals = [c for c in comparisons if c.get("status") == "proposed"]
				if not proposals:
					case_failures.append("request specifies a priced test but no proposal is reported")
				for proposal in proposals:
					if proposal.get("estimated_cost_usd") is None or abs(float(proposal["estimated_cost_usd"]) - needed) > 0.01:
						case_failures.append(f"test cost estimate should include both arms and setup fee (${needed:.2f})")
					if proposal.get("available_for_test_usd") is not None:
						fits = float(proposal["available_for_test_usd"]) + 0.01 >= needed
						if proposal.get("fits_budget") is not fits:
							case_failures.append("test budget-feasibility flag is inconsistent with cost and remaining budget")
					if req.get("decision_deadline") and proposal.get("timing_status") == "unknown_test_duration":
						notes.append("test timing cannot be verified from the supplied duration evidence")
					if not proposal.get("test_idea_extracted_from_request"):
						notes.append("test proposal lacks a specific request-derived creative hypothesis")

		if not row.get("rationale", "").strip():
			case_failures.append("rationale is empty")
		if not any(e.get("source_id") == req["campaign_id"] for e in evidence):
			notes.append("campaign brief is not cited in evidence_refs_json")
		if re.search(r"specific timestamp|cite.*image detail|inspect.*(?:cover|image|video|clip)|actual (?:shoe|still|clip)", question, re.I):
			notes.append("request asks for semantic creative inspection; local run only verifies media file properties, not scene/content meaning")
		if case_failures:
			status = "FAIL"
			notes.extend(case_failures)
		elif status == "FAIL":
			pass
		elif notes:
			status = "WARN"
		else:
			notes.append("schema, allocation, objective, secondary, booking, and test-budget checks passed")
		verdicts.append((cid, status, notes))

	missing = sorted(set(request_by_case) - set(output_counts))
	extra = sorted(set(output_counts) - set(request_by_case))
	duplicates = sorted(cid for cid, count in output_counts.items() if count != 1)
	global_failures = []
	if output_header != FIELDS:
		global_failures.append(f"header mismatch: {output_header}")
	if missing: global_failures.append(f"missing case IDs: {missing}")
	if extra: global_failures.append(f"extra case IDs: {extra}")
	if duplicates: global_failures.append(f"duplicate IDs: {duplicates}")

	counts = Counter(v[1] for v in verdicts)
	lines = ["# Evaluation report", "", "## Global checks", "",
			 f"- Scored requests: {len(requests)}", f"- Output data rows: {len(outputs)}",
			 f"- Header exact match: {'yes' if output_header == FIELDS else 'no'}",
			 f"- Missing IDs: {len(missing)}", f"- Extra IDs: {len(extra)}", f"- Duplicate IDs: {len(duplicates)}",
			 f"- Verdict counts: {counts['PASS']} PASS, {counts['WARN']} WARN, {counts['FAIL']} FAIL", ""]
	if global_failures:
		lines.extend(["Global failures:", *[f"- {x}" for x in global_failures], ""])
	lines.extend(["## Scope and known limits", "",
		"> This evaluator checks structural constraints, objective arithmetic where explicit, secondary safety, fixed bookings, and priced test feasibility. It does not prove all natural-language interpretations, statistical significance, causal validity, or semantic visual understanding. Local media inspection currently checks file presence and image properties; no vision model or video decoder is configured.", "",
		"## Case verdicts", ""])
	for cid, verdict, reasons in verdicts:
		lines.append(f"- {cid}: {verdict} - {'; '.join(reasons)}")
	EVAL_MD.parent.mkdir(parents=True, exist_ok=True)
	EVAL_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
	print(f"Wrote {len(verdicts)} case verdicts to {EVAL_MD}")
	print(f"Verdict totals: {counts['PASS']} PASS, {counts['WARN']} WARN, {counts['FAIL']} FAIL")


if __name__ == "__main__":
	evaluate()
