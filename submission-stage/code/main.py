import csv
import json
import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
	from PIL import Image
except ImportError:  # Image inspection remains optional for a standard-library run.
	Image = None


ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "dataset"
OUTPUT_CSV = ROOT / "output.csv"
USAGE_REPORT = ROOT / "code" / "evaluation" / "usage_report.md"
RUN_METADATA = ROOT / "code" / "evaluation" / "run_metadata.json"


def parse_date(value: str) -> datetime:
	return datetime.strptime(value, "%Y-%m-%d")


def load_sqlite_table(db_name: str, table_name: str) -> List[dict]:
	db_path = DATASET / db_name
	con = sqlite3.connect(str(db_path))
	con.row_factory = sqlite3.Row
	rows = [dict(row) for row in con.execute(f"SELECT * FROM {table_name}")]
	con.close()
	return rows


def latest_rows_by_key(
	rows: List[dict],
	key_fields: Tuple[str, ...],
	date_field: str,
	cutoff: datetime,
) -> List[dict]:
	latest: Dict[Tuple, dict] = {}
	for row in rows:
		row_date = parse_date(row[date_field])
		if row_date > cutoff:
			continue
		key = tuple(row[field] for field in key_fields)
		prev = latest.get(key)
		if prev is None or parse_date(prev[date_field]) < row_date:
			latest[key] = row
	return list(latest.values())


def to_float(value: Optional[str]) -> Optional[float]:
	if value is None or value == "":
		return None
	try:
		return float(value)
	except ValueError:
		return None


def clamp_non_negative(value: float) -> float:
	return max(0.0, value)


def budget_for_request(request: dict) -> float:
	return float(request["budget_usd"])


def date_leq(date_str: str, cutoff: datetime) -> bool:
	return parse_date(date_str) <= cutoff


@dataclass
class OptionStats:
	ad_id: str
	scope_id: str
	spend_usd: float
	outcomes: Optional[int]
	primary_name: str
	primary_value: Optional[float]
	primary_unit: str
	primary_status: str
	secondary_name: str
	secondary_value: Optional[float]
	secondary_status: str
	secondary_operator: str
	secondary_limit: float
	secondary_meets: Optional[bool]
	secondary_num: Optional[int]
	secondary_den: Optional[int]
	secondary_bounds: Optional[dict]
	source_outcome_ids: List[str]
	source_secondary_ids: List[str]
	source_delivery_ids: List[str]
	ad_source: str
	ad_copy: str
	cta: str
	media_path: str
	booking_amount: Optional[float]
	signed_contribution: Optional[float]
	brief_path: Optional[str]
	media_info: dict


class OrchestrateAgent:
	def __init__(self) -> None:
		self.requests = self._load_requests()
		self.scopes = load_sqlite_table("case_scopes.sqlite", "case_scopes")
		self.ads = load_sqlite_table("ads.sqlite", "ads")
		self.deliveries = load_sqlite_table("delivery_report.sqlite", "delivery_report")
		self.outcomes = load_sqlite_table("outcome_reports.sqlite", "outcome_reports")
		self.secondaries = load_sqlite_table("secondary_reports.sqlite", "secondary_reports")
		self.ab_tests = load_sqlite_table("ab_tests.sqlite", "ab_tests")
		self.ad_limits = load_sqlite_table("ad_limits.sqlite", "ad_limits")
		self.video_segments = load_sqlite_table("video_segment_metrics.sqlite", "video_segment_metrics")
		self.briefs_by_campaign = self._load_briefs()

		self.ad_by_id = {row["ad_id"]: row for row in self.ads}
		self.scopes_by_case = defaultdict(list)
		for row in self.scopes:
			if row["case_id"]:
				self.scopes_by_case[row["case_id"]].append(row)

		self.deliveries_by_scope_ad = defaultdict(list)
		self.deliveries_by_id = {}
		for row in self.deliveries:
			key = (row["scope_id"], row["ad_id"])
			self.deliveries_by_scope_ad[key].append(row)
			self.deliveries_by_id[row["delivery_id"]] = row

		self.outcomes_by_delivery = defaultdict(list)
		for row in self.outcomes:
			self.outcomes_by_delivery[row["delivery_id"]].append(row)

		self.secondaries_by_delivery = defaultdict(list)
		for row in self.secondaries:
			self.secondaries_by_delivery[row["delivery_id"]].append(row)

		self.ab_by_delivery = defaultdict(list)
		self.ab_by_comparison = defaultdict(list)
		for row in self.ab_tests:
			self.ab_by_delivery[row["delivery_id"]].append(row)
			self.ab_by_comparison[row["comparison_id"]].append(row)

		self.ad_limits_by_scope_ad = defaultdict(list)
		for row in self.ad_limits:
			self.ad_limits_by_scope_ad[(row["scope_id"], row["ad_id"])].append(row)

		self.video_by_delivery = defaultdict(list)
		for row in self.video_segments:
			self.video_by_delivery[row["delivery_id"]].append(row)

	def _load_briefs(self) -> Dict[str, dict]:
		"""Load campaign briefs and map them to campaigns through the ad catalog."""
		brand_by_campaign = {}
		for ad in self.ads:
			if ad.get("ad_source") == "campaign":
				brand_by_campaign.setdefault(ad["campaign_id"], ad["brand"])
		brief_dir = DATASET / "campaign_briefs"
		def norm(value):
			value = (value or "").casefold().replace("&", " and ")
			if value.strip() in {"at&t", "at and t"}:
				return "att"
			return re.sub(r"[^a-z0-9]", "", value)
		by_slug = {norm(p.stem): p for p in brief_dir.glob("*.md")}
		result = {}
		for campaign_id, brand in brand_by_campaign.items():
			slug = norm(brand)
			path = by_slug.get(slug)
			if path:
				result[campaign_id] = {"path": path, "text": path.read_text(encoding="utf-8")}
		return result

	def _inspect_media(self, media_path: str) -> dict:
		"""Read local creative assets and report verifiable file facts, never inferred visual claims."""
		if not media_path:
			return {"status": "no_media_asset"}
		path = ROOT / "dataset" / media_path
		if not path.is_file():
			return {"status": "missing", "path": media_path}
		info = {"status": "present", "path": media_path, "bytes": path.stat().st_size,
				"format": path.suffix.lstrip(".").lower()}
		try:
			with path.open("rb") as asset:
				header = asset.read(65536)
			if path.suffix.lower() in {".mp4", ".mov"}:
				ftyp = header.find(b"ftyp")
				info["container_brand"] = header[ftyp + 4:ftyp + 8].decode("ascii", "replace") if ftyp >= 0 else None
				info["inspection_scope"] = "video container header only; frame decoder unavailable"
		except OSError as exc:
			info["inspection_error"] = str(exc)
		if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"} and Image:
			try:
				with Image.open(path) as image:
					info.update({"width": image.width, "height": image.height,
								"image_format": image.format, "mode": image.mode})
					info["inspection_scope"] = "image decoded for file properties; no semantic vision model configured"
			except Exception as exc:
				info["inspection_error"] = str(exc)
		return info

	def _load_requests(self) -> List[dict]:
		with open(DATASET / "marketing_requests.csv", newline="", encoding="utf-8") as f:
			return list(csv.DictReader(f))

	def _request_signal(self, text: str, pattern: str) -> bool:
		return re.search(pattern, text, flags=re.IGNORECASE) is not None

	def _extract_min_confirmed(self, text: str) -> Optional[int]:
		match = re.search(r"require at least\s+(\d+)\s+confirmed outcomes", text, flags=re.IGNORECASE)
		if not match:
			return None
		return int(match.group(1))

	def _extract_per_arm_cost(self, text: str) -> Optional[float]:
		patterns = [
			r"\$(\d+(?:\.\d+)?)\s+per\s+arm",
			r"at least\s+\$(\d+(?:\.\d+)?)\s+of media per arm",
		]
		for pattern in patterns:
			match = re.search(pattern, text, flags=re.IGNORECASE)
			if match:
				return float(match.group(1))
		return None

	def _extract_setup_fee(self, text: str) -> float:
		patterns = [
			r"one[- ]time\s+\$(\d+(?:\.\d+)?)\s+(?:setup|setup and trafficking)\s+fee",
			r"\$(\d+(?:\.\d+)?)\s+one[- ]time\s+(?:setup|setup and trafficking)\s+fee",
		]
		for pattern in patterns:
			match = re.search(pattern, text, flags=re.IGNORECASE)
			if match:
				return float(match.group(1))
		return 0.0

	def _extract_test_idea(self, text: str) -> Optional[str]:
		patterns = [
			r"(?:A/B\s+)?test\s+of\s+([^?.]+)",
			r"tests?\s+whether\s+([^?.]+)",
			r"show\s+whether\s+([^?.]+)",
			r"tests?\s+that\s+([^?.]+)",
			r"tests?\s+if\s+([^?.]+)",
			r"tests?\s+for\s+([^?.]+)",
			r"tests?\s+to\s+determine\s+whether\s+([^?.]+)",
		]
		for pattern in patterns:
			m = re.search(pattern, text, re.I)
			if m:
				idea = re.split(r"\s+(?:Use|Assess|Specify|Count|Keep)\b", m.group(1), maxsplit=1, flags=re.I)[0].strip(" ,:;.")
				if idea:
					return idea[:240]
		return None

	def _extract_unresolved_cohort(self, text: str) -> Optional[dict]:
		"""Read explicit bounded-cohort audit wording from a request."""
		if not re.search(r"worst[- ]case|unresolved", text, flags=re.IGNORECASE):
			return None
		known = re.search(r"records?\s+(\d+)\s+misroutes?\s+among\s+(?:the\s+)?(\d+)", text, re.I)
		unresolved = re.search(r"(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:are\s+)?unresolved", text, re.I)
		cohort = re.search(r"fixed\s+(\d+)[- ]checkout cohort", text, re.I)
		if not (known and unresolved and cohort):
			return None
		word_values = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
					   "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
		unresolved_count = int(unresolved.group(1)) if unresolved.group(1).isdigit() else word_values[unresolved.group(1).casefold()]
		return {"known_misroutes": int(known.group(1)),
				"adjudicated": int(known.group(2)),
				"unresolved": unresolved_count,
				"denominator": int(cohort.group(1))}

	def _current_limit_row(self, scope_id: str, ad_id: str, cutoff: datetime) -> Optional[dict]:
		rows = [r for r in self.ad_limits_by_scope_ad.get((scope_id, ad_id), [])
				if date_leq(r["effective_on"], cutoff) and date_leq(r["reported_on"], cutoff)]
		if not rows:
			return None
		return max(rows, key=lambda r: (parse_date(r["effective_on"]), parse_date(r["reported_on"])))

	def _limit_terms(self, scope_id: str, ad_id: str, cutoff: datetime) -> Tuple[Optional[float], Optional[float], Optional[dict]]:
		row = self._current_limit_row(scope_id, ad_id, cutoff)
		if row is None:
			return None, None, None
		reason = row.get("reason") or ""
		contribution = re.search(r"contribution\s+is\s+\$(\d+(?:\.\d+)?)\s+per\s+qualifying", reason, re.I)
		if not contribution:
			contribution = re.search(r"signed\s+(?:per[- ]order|per[- ]unit)\s+contribution[^$]*\$([\d,]+(?:\.\d+)?)", reason, re.I)
		return row.get("max_spend_usd"), (float(contribution.group(1).replace(",", "")) if contribution else None), row

	def _request_contribution(self, request: dict, ad_id: str) -> Optional[float]:
		"""Extract a per-ad signed value only when the request explicitly ties it to that ad."""
		text = request["question"]
		patterns = [
			r"\$(\d+(?:\.\d+)?)\s+per\s+(?:qualifying\s+)?(?:unit|order|basket|purchase|booking)\s+(?:for|on)\s+" + re.escape(ad_id) + r"\b",
			r"\$(\d+(?:\.\d+)?)\s+for\s+" + re.escape(ad_id) + r"\b",
		]
		for pattern in patterns:
			m = re.search(pattern, text, re.I)
			if m:
				return float(m.group(1))
		return None

	def _latest_ad_limit_cap(self, scope_id: str, ad_id: str, cutoff: datetime) -> Optional[float]:
		row = self._current_limit_row(scope_id, ad_id, cutoff)
		return row.get("max_spend_usd") if row else None

	def _compute_option_stats(
		self,
		request: dict,
		scope: dict,
		ad_id: str,
		cutoff: datetime,
	) -> Optional[OptionStats]:
		deliveries = [
			d
			for d in self.deliveries_by_scope_ad.get((scope["scope_id"], ad_id), [])
			if date_leq(d["delivery_date"], cutoff)
		]
		if not deliveries:
			return None

		success_event = request["success_event"]
		secondary_metric = request["secondary_metric"]

		spend = float(sum(d["spend_usd"] for d in deliveries))
		total_outcomes = 0
		any_outcome = False
		pending_outcome = False
		source_outcome_ids: List[str] = []

		secondary_num = 0
		secondary_den = 0
		any_secondary = False
		pending_secondary = False
		source_secondary_ids: List[str] = []

		source_delivery_ids = [d["delivery_id"] for d in deliveries]

		for delivery in deliveries:
			outcome_rows = [
				r
				for r in self.outcomes_by_delivery.get(delivery["delivery_id"], [])
				if r["event"] == success_event and date_leq(r["reported_on"], cutoff)
			]
			latest_outcomes = latest_rows_by_key(
				outcome_rows,
				key_fields=("delivery_id", "event"),
				date_field="reported_on",
				cutoff=cutoff,
			)
			for row in latest_outcomes:
				source_outcome_ids.append(row["report_id"])
				if row["count"] is not None:
					any_outcome = True
					total_outcomes += int(row["count"])
				elif row.get("settles_on") and parse_date(row["settles_on"]) > cutoff:
					pending_outcome = True

			secondary_rows = [
				r
				for r in self.secondaries_by_delivery.get(delivery["delivery_id"], [])
				if r["metric"] == secondary_metric and date_leq(r["reported_on"], cutoff)
			]
			latest_secondary = latest_rows_by_key(
				secondary_rows,
				key_fields=("delivery_id", "metric"),
				date_field="reported_on",
				cutoff=cutoff,
			)
			for row in latest_secondary:
				source_secondary_ids.append(row["report_id"])
				if row["numerator"] is not None and row["denominator"] is not None:
					any_secondary = True
					secondary_num += int(row["numerator"])
					secondary_den += int(row["denominator"])
				elif row.get("settles_on") and parse_date(row["settles_on"]) > cutoff:
					pending_secondary = True

		objective = request["objective"]
		primary_name = objective
		primary_value: Optional[float]
		primary_unit = "count"
		primary_status = "unavailable"

		if objective == "cost_per_outcome":
			primary_name = "cost_per_outcome"
			primary_unit = "USD"
			if any_outcome and total_outcomes > 0:
				primary_value = round(spend / total_outcomes, 2)
				primary_status = "confirmed"
			elif pending_outcome:
				primary_value = None
				primary_status = "pending"
			else:
				primary_value = None
		elif objective == "max_confirmed_outcomes":
			primary_name = "max_confirmed_outcomes"
			primary_unit = "count"
			if any_outcome:
				primary_value = float(total_outcomes)
				primary_status = "confirmed"
			elif pending_outcome:
				primary_value = None
				primary_status = "pending"
			else:
				primary_value = None
		elif objective == "net_value":
			primary_name = "net_value"
			primary_unit = "USD"
			if any_outcome:
				per_outcome = to_float(request.get("outcome_value_usd"))
				incentive = to_float(request.get("incentive_cost_usd"))
				if per_outcome is None:
					per_outcome = 1.0
				if incentive is None:
					incentive = 0.0
				primary_value = round(total_outcomes * (per_outcome - incentive), 2)
				primary_status = "confirmed"
			elif pending_outcome:
				primary_value = None
				primary_status = "pending"
			else:
				primary_value = None
		else:
			primary_name = objective
			primary_unit = "count"
			if any_outcome:
				primary_value = float(total_outcomes)
				primary_status = "confirmed"
			elif pending_outcome:
				primary_value = None
				primary_status = "pending"
			else:
				primary_value = None

		secondary_value = None
		secondary_status = "unavailable"
		if pending_secondary:
			secondary_status = "pending"
		elif any_secondary and secondary_den > 0:
			secondary_value = round((secondary_num / secondary_den) * 100.0, 2)
			secondary_status = "confirmed"

		secondary_limit = float(request["secondary_limit_pct"])
		secondary_operator = request["secondary_operator"]
		secondary_meets: Optional[bool] = None
		if secondary_value is not None:
			if secondary_operator == "<=":
				secondary_meets = secondary_value <= secondary_limit
			elif secondary_operator == ">=":
				secondary_meets = secondary_value >= secondary_limit
		secondary_bounds = None
		cohort = self._extract_unresolved_cohort(request["question"])
		if cohort and pending_secondary:
			denominator = cohort["denominator"]
			known = cohort["known_misroutes"]
			unresolved = cohort["unresolved"]
			worst_count = known + unresolved
			max_allowed = math.floor((secondary_limit * denominator / 100.0) + 1e-9)
			best_rate = 100.0 * known / denominator
			worst_rate = 100.0 * worst_count / denominator
			secondary_bounds = {
				"best_case_rate_pct": round(best_rate, 4),
				"worst_case_rate_pct": round(worst_rate, 4),
				"fixed_denominator": denominator,
				"known_misroutes": known,
				"unresolved_count": unresolved,
				"max_additional_misroutes_tolerated": max(0, max_allowed - known),
			}
			secondary_value = round(worst_rate, 4)
			secondary_status = "bounded_pending"
			secondary_meets = (worst_rate <= secondary_limit if secondary_operator == "<=" else
						   worst_rate >= secondary_limit if secondary_operator == ">=" else None)

		ad_meta = self.ad_by_id.get(ad_id, {})
		booking_amount, signed_contribution, limit_row = self._limit_terms(scope["scope_id"], ad_id, cutoff)
		if signed_contribution is None:
			signed_contribution = self._request_contribution(request, ad_id)
		brief = self.briefs_by_campaign.get(request["campaign_id"], {})
		media_info = self._inspect_media(ad_meta.get("media_path", "") or "")
		question = request["question"]
		explicit_projection = bool(re.search(
			r"project(?:ed|ion)?\s+(?:whole\s+)?(?:qualifying\s+)?outcomes?|multiply.*outcomes.*spend|round.*projected",
			question, re.I))
		if objective == "max_confirmed_outcomes" and explicit_projection and booking_amount is not None and total_outcomes > 0 and spend > 0:
			primary_value = float(math.floor(booking_amount * total_outcomes / spend))
			primary_status = "confirmed"
		if objective == "net_value":
			unit_value = to_float(request.get("outcome_value_usd"))
			if signed_contribution is not None:
				unit_value = signed_contribution
			incentive = to_float(request.get("incentive_cost_usd")) or 0.0
			if total_outcomes > 0 and unit_value is not None:
				scope_max = to_float(scope.get("max_spend_usd"))
				spend_amount = booking_amount if booking_amount is not None and explicit_projection else min(
					budget_for_request(request), scope_max if scope_max is not None else budget_for_request(request))
				if limit_row and limit_row.get("max_spend_usd") is not None:
					spend_amount = min(spend_amount, float(limit_row["max_spend_usd"]))
				projected = (spend_amount * total_outcomes / spend if spend > 0 else 0.0)
				if explicit_projection:
					projected = math.floor(projected)
				primary_value = round(projected * (unit_value - incentive) - spend_amount, 2)
				primary_status = "confirmed"
			elif pending_outcome:
				primary_value = None
				primary_status = "pending"
			else:
				primary_value = None
				primary_status = "unavailable"
				primary_unit = "USD"
		return OptionStats(
			ad_id=ad_id,
			scope_id=scope["scope_id"],
			spend_usd=round(spend, 2),
			outcomes=total_outcomes if any_outcome else None,
			primary_name=primary_name,
			primary_value=primary_value,
			primary_unit=primary_unit,
			primary_status=primary_status,
			secondary_name=secondary_metric,
			secondary_value=secondary_value,
			secondary_status=secondary_status,
			secondary_operator=secondary_operator,
			secondary_limit=secondary_limit,
			secondary_meets=secondary_meets,
			secondary_num=secondary_num if any_secondary else None,
			secondary_den=secondary_den if any_secondary else None,
			secondary_bounds=secondary_bounds,
			source_outcome_ids=source_outcome_ids,
			source_secondary_ids=source_secondary_ids,
			source_delivery_ids=source_delivery_ids,
			ad_source=ad_meta.get("ad_source", "campaign"),
			ad_copy=ad_meta.get("ad_copy", "") or "",
			cta=ad_meta.get("cta", "") or "",
			media_path=ad_meta.get("media_path", "") or "",
			booking_amount=booking_amount,
			signed_contribution=signed_contribution,
			brief_path=str(brief.get("path")) if brief else None,
			media_info=media_info,
		)

	def _score_option(self, request: dict, option: OptionStats) -> float:
		if option.primary_value is None:
			return -math.inf
		if option.secondary_meets is not True:
			return -math.inf

		score = 0.0
		if request["objective"] == "cost_per_outcome":
			score = 1000.0 / max(option.primary_value, 0.01)
		elif request["objective"] == "net_value":
			if option.primary_value <= 0:
				return -math.inf
			score = option.primary_value
		else:
			score = option.primary_value

		return score

	def _build_creative_recommendations(
		self,
		request: dict,
		chosen_options: List[OptionStats],
	) -> List[dict]:
		question = request["question"]
		wants_creative = self._request_signal(
			question,
			r"creative|copy|visual|image|video|opening|cta|edit|refresh|keep visible|what should remain",
		)
		if not wants_creative or not chosen_options:
			return []

		pick = chosen_options[0]
		segments = []
		for delivery_id in pick.source_delivery_ids:
			segments.extend(self.video_by_delivery.get(delivery_id, []))

		if segments:
			best = max(
				segments,
				key=lambda s: (s.get("cta_clicks") or 0) / max(1, s.get("playbacks_at_start") or 1),
			)
			start_s = best["segment_start_ms"] / 1000.0
			end_s = best["segment_end_ms"] / 1000.0
			ref = f"{int(start_s // 60):02d}:{start_s % 60:04.1f}–{int(end_s // 60):02d}:{end_s % 60:04.1f}"
			return [
				{
					"ad_variant_id": pick.ad_id,
					"element": "video segment",
					"proposed_change": "Test opening with this measured segment while keeping audience, offer, placement, destination, and CTA fixed.",
					"reference": {"media_path": pick.media_path, "segment": ref,
								  "cta_clicks": best.get("cta_clicks"),
								  "playbacks_at_start": best.get("playbacks_at_start")},
				}
			]

		line = pick.ad_copy.strip().split(".")[0]
		if len(line) > 160:
			line = line[:157] + "..."
		return [
			{
				"ad_variant_id": pick.ad_id,
				"element": "primary copy",
				"proposed_change": "Keep the observed copy and CTA; test one request-relevant message change while holding audience, placement, offer, destination, and CTA fixed.",
				"reference": {"copy_line": line if line else None, "cta": pick.cta,
							  "media_file_inspection": pick.media_info},
			}
		]

	def _build_comparisons(
		self,
		request: dict,
		case_options: List[OptionStats],
		cutoff: datetime,
		remaining_budget: float,
	) -> List[dict]:
		comparisons = []

		used_delivery_ids = set()
		for option in case_options:
			used_delivery_ids.update(option.source_delivery_ids)

		seen_comparison = set()
		for delivery_id in used_delivery_ids:
			for row in self.ab_by_delivery.get(delivery_id, []):
				if not date_leq(row["reported_on"], cutoff):
					continue
				comp_id = row["comparison_id"]
				if comp_id in seen_comparison:
					continue
				seen_comparison.add(comp_id)
				comp_rows = [r for r in self.ab_by_comparison.get(comp_id, []) if date_leq(r["reported_on"], cutoff)]
				if not comp_rows:
					continue
				arms = sorted(set(r["arm_id"] for r in comp_rows))
				varied = sorted(set(r["changed_element"] for r in comp_rows))
				held = sorted(set(r["held_fixed"] for r in comp_rows))
				arm_results = []
				for arm_id in arms:
					arm_rows = [r for r in comp_rows if r["arm_id"] == arm_id]
					arm_results.extend(self._comparison_arm_result(request, r, cutoff) for r in arm_rows)
				control = next((a for a in arm_results if a["arm_id"] == arms[0]), None)
				treatment = next((a for a in arm_results if a["arm_id"] == arms[-1]), None)
				finding = "Completed comparison retrieved; inspect arm outcomes and secondary rates before applying it."
				if control and treatment and control.get("outcomes") is not None and treatment.get("outcomes") is not None:
					finding = (f"Treatment minus control: {treatment['outcomes'] - control['outcomes']} qualifying outcomes; "
							  f"the arm outcome counts are from records reported by {cutoff:%Y-%m-%d}.")
				comparisons.append(
					{
						"status": "analyzed",
						"comparison_id": comp_id,
						"arms": arms,
						"varied": varied,
						"held_fixed": held,
						"arm_results": arm_results,
						"finding": finding,
					}
				)

		needs_test = self._request_signal(request["question"], r"test|a/b|experiment|comparison")
		if needs_test:
			test_idea = self._extract_test_idea(request["question"])
			per_arm = self._extract_per_arm_cost(request["question"])
			setup_fee = self._extract_setup_fee(request["question"])
			estimated = round(per_arm * 2 + setup_fee, 2) if per_arm is not None else None
			window_days = None
			m = re.search(r"(?:results?|reporting|settlement)\s+(?:within|in)\s+(\d+)\s+days", request["question"], re.I)
			if m:
				window_days = int(m.group(1))
			deadline = request.get("decision_deadline")
			available_days = ((parse_date(deadline) - cutoff).days if deadline else None)
			if window_days is None:
				timing_status = "unknown_test_duration"
			else:
				timing_status = "fits_deadline" if available_days is not None and window_days <= available_days else "misses_or_unknown_deadline"
			comparisons.append(
				{
					"status": "proposed",
					"comparison_id": None,
					"arms": ["current creative", (f"candidate: {test_idea}" if test_idea else "candidate creative; specify one element before launch")],
					"varied": ([test_idea] if test_idea else ["one creative element; request does not specify which"]),
					"held_fixed": ["audience", "placement", "offer", "budget per arm"],
					"media_per_arm_usd": per_arm,
					"setup_fee_usd": setup_fee,
					"estimated_cost_usd": estimated,
					"available_for_test_usd": round(remaining_budget, 2),
					"fits_budget": (remaining_budget >= estimated if estimated is not None else None),
					"timing_status": timing_status,
					"available_days_to_deadline": available_days,
					"test_idea_extracted_from_request": test_idea,
					"decision_rule": "Switch if the edit improves the primary metric while the secondary metric still meets the limit after both arms settle.",
				}
			)

		return comparisons

	def _comparison_arm_result(self, request: dict, test_row: dict, cutoff: datetime) -> dict:
		delivery = self.deliveries_by_id.get(test_row["delivery_id"], {})
		if not delivery:
			return {"arm_id": test_row["arm_id"], "delivery_id": test_row["delivery_id"], "status": "delivery_missing"}
		outcomes = latest_rows_by_key(
			[r for r in self.outcomes_by_delivery.get(test_row["delivery_id"], [])
			 if r["event"] == request["success_event"] and date_leq(r["reported_on"], cutoff)],
			("delivery_id", "event"), "reported_on", cutoff)
		sec = latest_rows_by_key(
			[r for r in self.secondaries_by_delivery.get(test_row["delivery_id"], [])
			 if r["metric"] == request["secondary_metric"] and date_leq(r["reported_on"], cutoff)],
			("delivery_id", "metric"), "reported_on", cutoff)
		outcome_count = outcomes[0].get("count") if outcomes else None
		secondary_rate = None
		if sec and sec[0].get("numerator") is not None and sec[0].get("denominator"):
			secondary_rate = round(100 * sec[0]["numerator"] / sec[0]["denominator"], 4)
		return {"arm_id": test_row["arm_id"], "delivery_id": test_row["delivery_id"],
				"ad_id": delivery.get("ad_id"), "spend_usd": delivery.get("spend_usd"),
				"outcomes": outcome_count, "secondary_rate_pct": secondary_rate,
				"changed_element": test_row.get("changed_element"),
				"held_fixed": test_row.get("held_fixed")}

	def _build_evidence_refs(
		self,
		request: dict,
		case_options: List[OptionStats],
		allocations: List[dict],
		comparisons: List[dict],
		cutoff: datetime,
	) -> List[dict]:
		refs = [
			{
				"source_id": request["case_id"],
				"detail": f"Budget ${request['budget_usd']} with cutoff {cutoff.strftime('%Y-%m-%d')} and secondary limit {request['secondary_operator']} {request['secondary_limit_pct']}%.",
			}
		]
		brief = self.briefs_by_campaign.get(request["campaign_id"])
		if brief:
			primary = next((line.strip(" -*") for line in brief["text"].splitlines()
							if "**Primary metric**" in line), None)
			refs.append({"source_id": request["campaign_id"],
						 "detail": f"Campaign brief {brief['path'].relative_to(ROOT)}; primary metric: {primary or 'see brief'}"})

		allocated_scope_ids = {a["scope"]["scope_id"] for a in allocations}
		for scope in self.scopes_by_case.get(request["case_id"], []):
			if scope["scope_id"] in allocated_scope_ids:
				refs.append(
					{
						"source_id": scope["scope_id"],
						"detail": f"Eligible placement with scope cap ${scope.get('max_spend_usd') or 0}.",
					}
				)

		added = set()
		for option in case_options:
			for report_id in option.source_outcome_ids + option.source_secondary_ids + option.source_delivery_ids:
				if report_id in added:
					continue
				added.add(report_id)
				refs.append(
					{
						"source_id": report_id,
						"detail": "Supports reported performance for allocation or constraint checks.",
					}
				)

			latest = self._current_limit_row(option.scope_id, option.ad_id, cutoff)
			if latest and latest["limit_id"] not in added:
				added.add(latest["limit_id"])
				refs.append({"source_id": latest["limit_id"], "detail": latest["reason"]})
			if option.media_path:
				refs.append({"source_id": option.media_path,
							 "detail": f"Local creative asset inspected for presence and file properties: {option.media_info}."})
			if option.secondary_bounds:
				refs.append({"source_id": request["case_id"],
							 "detail": f"Request audit wording supplies bounded cohort counts: {option.secondary_bounds}."})

		for comp in comparisons:
			if comp.get("comparison_id"):
				refs.append(
					{
						"source_id": comp["comparison_id"],
						"detail": "Completed A/B comparison used in decision context.",
					}
				)

		return refs

	def solve_case(self, request: dict) -> dict:
		case_id = request["case_id"]
		cutoff = parse_date(request["as_of"])
		budget = float(request["budget_usd"])

		scopes = [
			s
			for s in self.scopes_by_case.get(case_id, [])
			if int(s.get("eligible") or 0) == 1
		]

		options: List[OptionStats] = []
		for scope in scopes:
			scope_id = scope["scope_id"]
			ad_ids = [
				ad_id
				for (s_id, ad_id), _ in self.deliveries_by_scope_ad.items()
				if s_id == scope_id
			]
			for ad_id in set(ad_ids):
				stat = self._compute_option_stats(request, scope, ad_id, cutoff)
				if stat:
					options.append(stat)

		min_confirmed = self._extract_min_confirmed(request["question"])
		only_one_block = bool(re.search(
			r"book at most one (?:complete )?block|reservations are full[- ]budget alternatives|at most one complete block|one fixed booking",
			request["question"], re.I))

		best_by_scope: Dict[str, Tuple[OptionStats, float]] = {}
		for option in options:
			score = self._score_option(request, option)
			if min_confirmed is not None and (option.outcomes or 0) < min_confirmed:
				score = -math.inf
			prev = best_by_scope.get(option.scope_id)
			if prev is None or score > prev[1]:
				best_by_scope[option.scope_id] = (option, score)

		ranked = sorted(best_by_scope.values(), key=lambda pair: pair[1], reverse=True)

		allocations = []
		spent = 0.0
		chosen: List[OptionStats] = []
		for option, score in ranked:
			if not math.isfinite(score):
				continue
			scope = next((s for s in scopes if s["scope_id"] == option.scope_id), None)
			if not scope:
				continue
			scope_cap = to_float(scope.get("max_spend_usd"))
			ad_cap = self._latest_ad_limit_cap(option.scope_id, option.ad_id, cutoff)
			cap = scope_cap if scope_cap is not None else budget
			if ad_cap is not None:
				cap = min(cap, ad_cap)

			room = clamp_non_negative(budget - spent)
			if only_one_block:
				allocation = option.booking_amount if option.booking_amount is not None else 0.0
				if allocation > cap or allocation > room:
					continue
			else:
				allocation = min(cap, room)
			if allocation <= 0:
				continue

			allocations.append(
				{
					"ad_variant_id": option.ad_id,
					"scope": {"scope_id": option.scope_id},
					"allocation_usd": round(allocation, 2),
				}
			)
			spent += allocation
			chosen.append(option)
			if only_one_block or spent >= budget - 1e-9:
				break

		decision_metrics = []
		for option in sorted(options, key=lambda o: (o.scope_id, o.ad_id)):
			entry = {
				"ad_variant_id": option.ad_id,
				"scope": {"scope_id": option.scope_id},
				"spend_usd": round(option.spend_usd, 2),
				"qualifying_outcomes": option.outcomes,
				"primary": {
					"name": option.primary_name,
					"value": option.primary_value,
					"unit": option.primary_unit,
					"status": option.primary_status,
				},
				"secondary": {
					"name": option.secondary_name,
					"value": option.secondary_value,
					"unit": "percent",
					"status": option.secondary_status,
					"operator": option.secondary_operator,
					"limit": option.secondary_limit,
					"meets_limit": option.secondary_meets,
				},
			}
			if option.secondary_num is not None and option.secondary_den is not None:
				entry["secondary"]["numerator"] = option.secondary_num
				entry["secondary"]["denominator"] = option.secondary_den
			if option.secondary_bounds:
				entry["secondary"]["bounds"] = option.secondary_bounds
			if option.booking_amount is not None:
				entry["booking_amount_usd"] = option.booking_amount
			if option.signed_contribution is not None:
				entry["signed_contribution_per_outcome_usd"] = option.signed_contribution
			if option.brief_path:
				entry["campaign_brief"] = option.brief_path
			if option.media_path:
				entry["media_asset"] = option.media_info
			decision_metrics.append(entry)

		remaining_budget = round(clamp_non_negative(budget - spent), 2)
		creative_recs = self._build_creative_recommendations(request, chosen)
		comparisons = self._build_comparisons(request, options, cutoff, remaining_budget)
		evidence_refs = self._build_evidence_refs(request, options, allocations, comparisons, cutoff)

		if chosen:
			lead = chosen[0]
			if request["objective"] == "net_value":
				rationale = (f"Selected {lead.ad_id} in {lead.scope_id}: estimated net value ${lead.primary_value:.2f} "
							f"using qualifying outcomes, signed per-outcome value, incentive, and planned spend; "
							f"{request['secondary_metric']} is {lead.secondary_value}% against {request['secondary_operator']} {request['secondary_limit_pct']}%.")
			elif only_one_block:
				rationale = (f"Selected the complete ${lead.booking_amount:.2f} block for {lead.ad_id}; "
							f"projected qualifying outcomes are {lead.primary_value:.0f} after rounding down. "
							f"The secondary constraint passes.")
			else:
				rationale = (f"Selected {lead.ad_id} in {lead.scope_id} using the request's {lead.primary_name} evidence; "
							f"the secondary metric passes at {lead.secondary_value}% versus the {request['secondary_limit_pct']}% limit.")
		else:
			rationale = "No allocation: no option has confirmed primary evidence, a known positive economic case where required, and a secondary rate within the stated limit by the cutoff."
		bounded_failures = [o for o in options if o.secondary_bounds and o.secondary_meets is False]
		if bounded_failures:
			failed = bounded_failures[0]
			bounds = failed.secondary_bounds
			rationale += (f" Withheld {failed.ad_id}: its unresolved-cohort worst case is "
						  f"{bounds['worst_case_rate_pct']}%, above the {failed.secondary_limit}% ceiling; "
						  f"at most {bounds['max_additional_misroutes_tolerated']} additional misroutes are tolerable.")

		return {
			"case_id": case_id,
			"allocations_json": json.dumps(allocations, ensure_ascii=False, separators=(",", ":")),
			"unallocated_budget_usd": remaining_budget,
			"decision_metrics_json": json.dumps(decision_metrics, ensure_ascii=False, separators=(",", ":")),
			"creative_recommendations_json": json.dumps(creative_recs, ensure_ascii=False, separators=(",", ":")),
			"comparisons_json": json.dumps(comparisons, ensure_ascii=False, separators=(",", ":")),
			"evidence_refs_json": json.dumps(evidence_refs, ensure_ascii=False, separators=(",", ":")),
			"rationale": rationale,
		}

	def run(self) -> List[dict]:
		rows = [self.solve_case(request) for request in self.requests]
		return rows


def write_output(rows: List[dict]) -> None:
	fieldnames = [
		"case_id",
		"allocations_json",
		"unallocated_budget_usd",
		"decision_metrics_json",
		"creative_recommendations_json",
		"comparisons_json",
		"evidence_refs_json",
		"rationale",
	]
	with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
		writer = csv.DictWriter(f, fieldnames=fieldnames)
		writer.writeheader()
		writer.writerows(rows)


def write_usage_report(request_count: int) -> None:
	report = f"""# Token usage and cost report

- Provider: local heuristic engine
- Model: deterministic data-driven scorer (no external model calls)
- Model calls: 0
- Input tokens: 0
- Output tokens: 0
- Total tokens: 0
- Average tokens per request: 0
- Estimated total cost (USD): 0
- Estimated cost per request (USD): 0
- Requests in run: {request_count}
"""
	USAGE_REPORT.parent.mkdir(parents=True, exist_ok=True)
	USAGE_REPORT.write_text(report, encoding="utf-8")

	metadata = {
		"provider": "local",
		"model": "heuristic",
		"model_calls": 0,
		"input_tokens": 0,
		"output_tokens": 0,
		"total_tokens": 0,
		"estimated_total_cost_usd": 0,
		"requests": request_count,
	}
	RUN_METADATA.write_text(json.dumps(metadata, indent=2), encoding="utf-8")


def main() -> None:
	agent = OrchestrateAgent()
	rows = agent.run()
	write_output(rows)
	write_usage_report(len(rows))
	print(f"Wrote {len(rows)} rows to {OUTPUT_CSV}")


if __name__ == "__main__":
	main()
