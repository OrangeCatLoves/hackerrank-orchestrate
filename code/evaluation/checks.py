"""Deterministic checks. Written against the raw files on purpose: nothing is imported from campaign_agent,
so a bug in the agent's ledger or solver cannot hide itself here."""
from __future__ import annotations

import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
OBJECTIVE_UNIT = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}


class Raw:
    """Every table in memory, keyed for lookup."""

    def __init__(self, dataset: Path):
        self.dataset = dataset
        self.requests = {}
        for name in ("sample_marketing_requests.csv", "marketing_requests.csv"):
            with open(dataset / name, encoding="utf-8", newline="") as fh:
                self.requests.update({r["case_id"]: r for r in csv.DictReader(fh)})
        self.scopes = {r["scope_id"]: r for r in self.table("case_scopes")}
        self.ads = {r["ad_id"]: r for r in self.table("ads")}
        self.deliveries = {r["delivery_id"]: r for r in self.table("delivery_report")}
        self.limits = self.table("ad_limits")
        self.outcomes, self.secondary = defaultdict(list), defaultdict(list)
        self.tests, self.by_scope, self.published = defaultdict(list), defaultdict(list), {}
        for r in self.table("outcome_reports"):
            self.outcomes[r["delivery_id"]].append(r)
            self.published[r["report_id"]] = (r["reported_on"], r["delivery_id"])
        for r in self.table("secondary_reports"):
            self.secondary[r["delivery_id"]].append(r)
            self.published[r["report_id"]] = (r["reported_on"], r["delivery_id"])
        for r in self.table("video_segment_metrics"):
            self.published[r["segment_report_id"]] = (r["reported_on"], r["delivery_id"])
        for r in self.table("ab_tests"):
            self.tests[r["delivery_id"]].append(r)
            self.published[r["comparison_id"]] = (r["reported_on"], r["delivery_id"])
        for r in self.limits:
            self.published[r["limit_id"]] = (r["reported_on"], None)
        for d in self.deliveries.values():
            self.by_scope[d["scope_id"]].append(d)
            self.published[d["delivery_id"]] = (d["delivery_date"], d["delivery_id"])

    def table(self, name: str) -> list[dict]:
        con = sqlite3.connect(f"file:{(self.dataset / (name + '.sqlite')).as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute(f"select * from {name}")]
        con.close()
        return rows

    def case_scopes(self, case_id: str) -> list[dict]:
        return [s for s in self.scopes.values() if s["case_id"] == case_id]

    def live_limit(self, scope_id: str, ad_id: str, as_of: str) -> dict | None:
        best = None
        for r in self.limits:
            if (r["scope_id"], r["ad_id"]) == (scope_id, ad_id) and r["reported_on"] <= as_of and r["effective_on"] <= as_of:
                if best is None or r["effective_on"] > best["effective_on"]:
                    best = r
        return best


def meets(numerator, denominator, operator: str, limit: float):
    if numerator is None or not denominator:
        return None
    # Integer form avoids a rounding error at an exact boundary such as 47 of 50 against 94%.
    left, right = round(numerator * 1_000_000), round(limit * denominator * 10_000)
    return left <= right if operator == "<=" else left >= right


def recompute(raw: Raw, case_id: str, cited: set[str], declared: dict) -> dict[tuple, dict]:
    """(ad, scope) to spend, outcomes and secondary counts. Uses the outcome reports the plan relies on.
    If they were the right ones to rely on is graded by the model review, which sees every definition."""
    req = raw.requests[case_id]
    out = {}
    for s in raw.case_scopes(case_id):
        if not s["eligible"]:
            continue
        for d in raw.by_scope[s["scope_id"]]:
            if d["delivery_date"] > req["as_of"]:
                continue
            seen = sorted((o for o in raw.outcomes[d["delivery_id"]] if o["event"] == req["success_event"]
                           and o["reported_on"] <= req["as_of"]), key=lambda o: o["reported_on"])
            # A plan may also cite a rejected snapshot to explain it, so the declared governing report comes first.
            chosen = ([o for o in seen if o["report_id"] == declared.get(d["delivery_id"])]
                      or [o for o in seen if o["report_id"] in cited] or seen)[-1:]
            sec = sorted((x for x in raw.secondary[d["delivery_id"]] if x["metric"] == req["secondary_metric"]
                          and x["reported_on"] <= req["as_of"]), key=lambda x: x["reported_on"])[-1:]
            row = out.setdefault((d["ad_id"], s["scope_id"]), {"spend": 0.0, "n": 0, "num": 0, "den": 0, "snapshots": [],
                                                               "options": []})
            row["spend"] += d["spend_usd"]
            row["n"] = None if row["n"] is None or not chosen or chosen[0]["count"] is None else row["n"] + chosen[0]["count"]
            row["num"] = None if row["num"] is None or not sec or sec[0]["numerator"] is None else row["num"] + sec[0]["numerator"]
            row["den"] += (sec[0]["denominator"] or 0) if sec else 0
            row["snapshots"] += [o["report_id"] for o in chosen]
            row["options"] += [(o["report_id"], o["count"]) for o in seen]
    return out


def visible(raw: Raw, case_id: str, source: str) -> str | None:
    """None if the citation is usable, otherwise the reason it is not."""
    req = raw.requests[case_id]
    if source == case_id or source == req["campaign_id"]:
        return None
    if source in raw.ads:
        return None if raw.ads[source]["campaign_id"] == req["campaign_id"] else "ad from another campaign"
    if source in raw.scopes:
        owner = raw.scopes[source]["case_id"]
        return None if owner in (None, case_id) else "scope from another case"
    if source not in raw.published:
        return "no such record"
    when, delivery = raw.published[source]
    if when > req["as_of"]:
        return f"published {when}, after the cutoff {req['as_of']}"
    if delivery and raw.scopes[raw.deliveries[delivery]["scope_id"]]["case_id"] not in (None, case_id):
        return "record from another case"
    return None


def check_plan(raw: Raw, row: dict, trace: dict | None) -> list[tuple[str, str, str]]:
    """List of (area, check, problem). Empty when the plan is clean."""
    bad: list[tuple[str, str, str]] = []
    case_id = row["case_id"]
    req = raw.requests[case_id]
    cells = {}
    for col in HEADER:
        if col.endswith("_json"):
            try:
                cells[col] = json.loads(row[col]) if isinstance(row[col], str) else row[col]
                if not isinstance(cells[col], list) or not all(isinstance(x, dict) for x in cells[col]):
                    raise ValueError("not an array of objects")
            except ValueError as exc:
                return [("schema", col, str(exc))]
    alloc, metrics = cells["allocations_json"], cells["decision_metrics_json"]
    comparisons, refs = cells["comparisons_json"], cells["evidence_refs_json"]
    budget, limit = float(req["budget_usd"]), float(req["secondary_limit_pct"])
    cited = {r["source_id"] for r in refs}
    rules = ((trace or {}).get("attempts") or [{}])[-1].get("accepted", {}).get("rules", {})
    facts = recompute(raw, case_id, cited, rules.get("governing_reports", {}))

    # ---- decision: budget, eligibility, caps, secondary limit ----
    total = sum(a["allocation_usd"] for a in alloc)
    if abs(total + float(row["unallocated_budget_usd"]) - budget) > 0.005:
        bad.append(("decision", "budget", f"{total} + {row['unallocated_budget_usd']} is not {budget}"))
    by_scope, pairs = defaultdict(float), set()
    for a in alloc:
        ad, sid, usd = a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]
        by_scope[sid] += usd
        if (ad, sid) in pairs:
            bad.append(("decision", "duplicate", f"{ad} in {sid} appears twice"))
        pairs.add((ad, sid))
        scope = raw.scopes.get(sid)
        if not scope or scope["case_id"] != case_id or not scope["eligible"]:
            bad.append(("decision", "eligibility", f"{sid} is not an eligible scope of this case"))
            continue
        if raw.ads.get(ad, {}).get("ad_source") != "campaign" or usd <= 0:
            bad.append(("decision", "eligibility", f"{ad} for {usd} is not a fundable client line"))
        cap = raw.live_limit(sid, ad, req["as_of"])
        if cap and cap["max_spend_usd"] is not None and usd > cap["max_spend_usd"] + 0.005:
            bad.append(("decision", "ad cap", f"{ad} gets {usd}, above {cap['limit_id']} at {cap['max_spend_usd']}"))
        f = facts.get((ad, sid))
        if not f or not f["n"]:
            bad.append(("decision", "support", f"{ad} in {sid} has no confirmed qualifying outcome"))
            continue
        worst = rules.get("pending_worst_case_numerators", {})
        ok = meets(f["num"], f["den"], req["secondary_operator"], limit)
        if ok is None and worst:
            ok = meets(sum(worst.values()), f["den"], req["secondary_operator"], limit)
        if not ok:
            bad.append(("decision", "secondary limit", f"{ad} in {sid}: {f['num']} of {f['den']} does not pass "
                        f"{req['secondary_operator']}{limit:g}%"))
    for sid, usd in by_scope.items():
        cap = raw.scopes.get(sid, {}).get("max_spend_usd")
        if cap is not None and usd > cap + 0.005:
            bad.append(("decision", "scope cap", f"{sid} gets {usd}, above {cap}"))

    # ---- decision: was better evidence or usable room left without a stated reason? ----
    excluded = {(x["ad_id"], x.get("scope_id")) for x in rules.get("exclusions", [])}
    per_ad_value = rules.get("value_per_outcome_by_ad", {})

    def score(key):
        f = facts[key]
        if req["objective"] != "net_value":
            return f["n"] / f["spend"]
        value = per_ad_value.get(key[0], float(req["outcome_value_usd"] or 0) - float(req["incentive_cost_usd"] or 0))
        return f["n"] * value / f["spend"]

    if not any(rules.get(k) for k in ("fixed_blocks", "min_confirmed_outcomes", "shared_caps", "extra_guardrails")):
        for key, f in facts.items():
            if not f["n"] or not meets(f["num"], f["den"], req["secondary_operator"], limit):
                continue
            if (key[0], key[1]) in excluded or (key[0], None) in excluded:
                continue
            got = sum(a["allocation_usd"] for a in alloc if (a["ad_variant_id"], a["scope"]["scope_id"]) == key)
            cap = raw.live_limit(key[1], key[0], req["as_of"])
            room = min(x for x in (
                float("inf") if not cap or cap["max_spend_usd"] is None else cap["max_spend_usd"] - got,
                float("inf") if raw.scopes[key[1]]["max_spend_usd"] is None else raw.scopes[key[1]]["max_spend_usd"] - by_scope[key[1]]))
            if room > 0.005 and float(row["unallocated_budget_usd"]) > 0.005:
                bad.append(("decision", "unused room", f"{key[0]} in {key[1]} qualifies and could take {room:g} more"))
            same = [p for p in pairs if p[1] == key[1] and p in facts and facts[p]["n"] and p != key]
            ad_room = float("inf") if not cap or cap["max_spend_usd"] is None else cap["max_spend_usd"] - got
            for p in same:
                if ad_room > 0.005 and score(key) > score(p) * 1.0001:
                    bad.append(("decision", "efficiency", f"{key[0]} beats funded {p[0]} in {key[1]} and passes the limit"))

    # ---- reasoning: reported metrics ----
    listed = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in metrics}
    for key, f in facts.items():
        m = listed.get(key)
        if not m:
            bad.append(("reasoning", "metrics", f"{key[0]} in {key[1]} has evidence but no metric row"))
            continue
        p, s = m["primary"], m["secondary"]
        if p["unit"] != OBJECTIVE_UNIT[req["objective"]]:
            bad.append(("reasoning", "metrics", f"{key}: unit {p['unit']}"))
        if p["status"] != "projected":
            if f["n"] is None:
                want = None
            elif req["objective"] == "cost_per_outcome":
                want = f["spend"] / f["n"] if f["n"] else None
            elif req["objective"] == "max_confirmed_outcomes":
                want = f["n"]
            else:
                want = score(key) * f["spend"] - f["spend"]
            if (want is None) != (p["value"] is None) or (want is not None and abs(want - p["value"]) > 0.0051):
                bad.append(("reasoning", "metrics", f"{key[0]} in {key[1]}: primary {p['value']}, recomputed {want}"))
        want = 100 * f["num"] / f["den"] if f["num"] is not None and f["den"] else None
        if (want is None) != (s["value"] is None) or (want is not None and abs(want - s["value"]) > 0.0051):
            bad.append(("reasoning", "metrics", f"{key[0]} in {key[1]}: secondary {s['value']}, recomputed {want}"))
        if want is not None and s["meets_limit"] is not meets(f["num"], f["den"], req["secondary_operator"], limit):
            bad.append(("reasoning", "metrics", f"{key[0]} in {key[1]}: wrong limit result"))

    # ---- reasoning: comparisons ----
    recorded = defaultdict(set)
    for s in raw.case_scopes(case_id):
        for d in raw.by_scope[s["scope_id"]]:
            for t in raw.tests[d["delivery_id"]]:
                if t["reported_on"] <= req["as_of"]:
                    recorded[t["comparison_id"]].add(t["arm_id"])
    for c in comparisons:
        if c["status"] == "analyzed" and recorded.get(c["comparison_id"]) != set(c["arms"]):
            bad.append(("reasoning", "comparison", f"{c['comparison_id']} arms {c['arms']} do not match the record"))
        if c["status"] == "proposed" and not (c.get("decision_rule") and c.get("varied") and c.get("held_fixed")):
            bad.append(("reasoning", "comparison", "a proposed test lacks its change, controls or decision rule"))
        if "available_for_test_usd" in c:
            left = float(row["unallocated_budget_usd"])
            if abs(c["available_for_test_usd"] - left) > 0.005 or c.get("fits_budget") != (c["estimated_cost_usd"] <= left + 0.005):
                bad.append(("reasoning", "test cost", f"cost {c.get('estimated_cost_usd')} against {left} left is misreported"))
    for cid in set(recorded) - {c.get("comparison_id") for c in comparisons}:
        bad.append(("reasoning", "comparison", f"completed test {cid} is not reported"))

    # ---- evidence: citations and retrieval ----
    for r in refs:
        why = visible(raw, case_id, r["source_id"])
        if why:
            bad.append(("evidence", "citation", f"{r['source_id']}: {why}"))
    for c in cells["creative_recommendations_json"]:
        why = c.get("source_id") and visible(raw, case_id, c["source_id"])
        if why:
            bad.append(("evidence", "citation", f"{c['source_id']}: {why}"))
    for a in alloc:
        used = [d["delivery_id"] for d in raw.by_scope[a["scope"]["scope_id"]] if d["ad_id"] == a["ad_variant_id"]]
        if not cited & set(used):
            bad.append(("evidence", "citation", f"no delivery is cited for funded {a['ad_variant_id']}"))
    if trace is not None:
        tools = {s["tool"] for a in trace["attempts"][-1:] for s in a["steps"] if "tool" in s}
        for name in ("read_request", "query_performance", "query_experiments"):
            if name not in tools:
                bad.append(("evidence", "retrieval", f"the trace has no {name} call"))
    if not row["rationale"].strip():
        bad.append(("schema", "rationale", "empty"))
    return bad


def evidence_digest(raw: Raw, case_id: str) -> dict:
    """The raw visible evidence, compact, for the model that grades reasoning."""
    req = raw.requests[case_id]
    cut = req["as_of"]

    def slim(r, *keys):
        return {k: r[k] for k in keys if r[k] is not None}

    deliveries, ads = [], set()
    for s in raw.case_scopes(case_id):
        for d in raw.by_scope[s["scope_id"]]:
            ads.add(d["ad_id"])
            deliveries.append(slim(d, "delivery_id", "ad_id", "scope_id", "delivery_date", "spend_usd", "clicks", "impressions") | {
                "outcome_reports": [slim(o, "report_id", "event", "count", "reported_on", "settles_on", "measurement_definition")
                                    for o in raw.outcomes[d["delivery_id"]] if o["reported_on"] <= cut],
                "secondary_reports": [slim(o, "report_id", "metric", "numerator", "denominator", "reported_on", "settles_on")
                                      for o in raw.secondary[d["delivery_id"]] if o["reported_on"] <= cut],
                "ab": [slim(t, "comparison_id", "arm_id", "assignment_method", "changed_element", "held_fixed")
                       for t in raw.tests[d["delivery_id"]] if t["reported_on"] <= cut]})
    scopes = [slim(s, "scope_id", "country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band",
                   "eligible", "max_spend_usd")
              for s in raw.case_scopes(case_id)]
    mine = {s["scope_id"] for s in scopes}
    brief = next((p.read_text(encoding="utf-8") for p in sorted((raw.dataset / "campaign_briefs").glob("*.md"))
                  if f"`{req['campaign_id']}`" in p.read_text(encoding="utf-8")), None)
    return {"campaign_brief": brief, "scopes": scopes, "deliveries": deliveries,
            "ad_limits": [slim(l, "limit_id", "ad_id", "max_spend_usd", "effective_on", "reported_on", "reason")
                          for l in raw.limits if l["scope_id"] in mine and l["reported_on"] <= cut],
            "ads": [slim(raw.ads[a], "ad_id", "ad_copy", "cta", "media_path") for a in sorted(ads)]}
