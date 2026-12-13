"""Composes the output row from verified numbers plus the model's reasoning, and rejects unsupported plans."""
from __future__ import annotations

import re
from datetime import date

from . import ledger
from .data import Case

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def words(name: str) -> str:
    return name.replace("_", " ")


def day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def money(x: float) -> str:
    return f"${x:,.2f}".removesuffix(".00")


def r2(x):
    return None if x is None else round(x, 2)


def decision_metrics(case: Case, solved: dict) -> list[dict]:
    req, out = case.request, []
    for c in solved["candidates"]:
        primary = {"name": req["objective"], "value": r2(c["primary_value"]), "unit": c["primary_unit"],
                   "status": c["primary_status"]}
        row = {"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]}, "spend_usd": c["spend_usd"],
               "qualifying_outcomes": c["qualifying_outcomes"], "primary": primary}
        if c.get("projection"):
            p = c["projection"]
            value = p["objective_value"]
            if req["objective"] == "cost_per_outcome" and p["projected_outcomes"]:
                value = p["price_usd"] / p["projected_outcomes"]
            row["primary"] = dict(primary, value=r2(value), status="projected")
            row["projection"] = {k: v for k, v in p.items() if k != "objective_value"}
        secondary = {"name": req["secondary_metric"], "value": r2(c["secondary_rate_pct"]), "unit": "percent",
                     "status": c["secondary_status"], "operator": req["secondary_operator"],
                     "limit": req["secondary_limit_pct"], "meets_limit": c["meets_limit"]}
        if c["secondary_status"] == "worst_case":
            secondary.update(value=None, status="pending", worst_case_value=r2(c["secondary_rate_pct"]))
        row["secondary"] = secondary
        out.append(row)
    return out


def base_evidence(case: Case, solved: dict) -> list[dict]:
    req = case.request
    goal = {"cost_per_outcome": "Lower cost per", "max_confirmed_outcomes": "Maximize confirmed",
            "net_value": "Maximize net value from"}[req["objective"]]
    refs = [(case.id, f"{goal} {words(req['success_event'])}. The budget is {money(req['budget_usd'])}, the "
             f"{words(req['secondary_metric'])} must be {req['secondary_operator']} {req['secondary_limit_pct']:g}% "
             f"and the evidence cutoff is {day(case.as_of)}.")]
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in solved["allocations"]}
    for sid in dict.fromkeys(c["scope_id"] for c in solved["candidates"]):
        s = case.scopes[sid]
        cap = "No scope spend cap" if s["max_spend_usd"] is None else f"Spend cap {money(s['max_spend_usd'])}"
        refs.append((sid, f"Eligible placement in {s['region']}. {cap}."))
    for c in solved["candidates"]:
        region = case.scopes[c["scope_id"]]["region"]
        for did in c["delivery_ids"]:
            d = case.deliveries[did]
            o = ledger.choose_outcome(case, d, solved["rules"].get("governing_reports", {}))
            s = ledger.choose_secondary(d, req["secondary_metric"])
            if o:
                refs.append((o["report_id"], f"{c['ad_id']} in {region}: " + (
                    f"{o['count']} qualifying outcomes." if o["count"] is not None
                    else f"qualifying outcomes pending, expected {day(o['settles_on'])}.")))
            if s:
                refs.append((s["report_id"], f"{c['ad_id']} in {region}: {words(s['metric'])} " + (
                    f"was {s['numerator']} of {s['denominator']} over {s['window_days']} days."
                    if s["numerator"] is not None else f"is pending, expected {day(s['settles_on'])}.")))
            if (c["ad_id"], c["scope_id"]) in funded:
                refs.append((did, f"{c['ad_id']} ran in {region} on {day(d['delivery_date'])} and spent "
                             f"{money(d['spend_usd'])}."))
        if c["ad_limit_id"] and c["ad_cap_usd"] is not None:
            refs.append((c["ad_limit_id"], f"{c['ad_id']} in {region} is capped at {money(c['ad_cap_usd'])} at the cutoff."))
    return [{"source_id": a, "detail": b} for a, b in refs]


def visible_sources(case: Case) -> set[str]:
    ids = {case.id, case.request["campaign_id"], *case.scopes, *case.ads, *(l["limit_id"] for l in case.limits)}
    for d in case.deliveries.values():
        ids |= {d["delivery_id"], d["scope_id"]}
        ids |= {o["report_id"] for o in d["outcomes"]} | {s["report_id"] for s in d["secondary"]}
        ids |= {s["segment_report_id"] for s in d["segments"]} | {a["comparison_id"] for a in d["ab"]}
    return ids


NUMBER = re.compile(r"(?<![\w.:/–-])\$?(\d[\d,]*(?:\.\d+)?)(?![\w:]|[.,]\d)")


def numbers(text: str) -> list[tuple[float, int]]:
    out = []
    for m in NUMBER.finditer(text):
        raw = m.group(1).replace(",", "").rstrip(".")
        out.append((float(raw), len(raw.split(".")[1]) if "." in raw else 0))
    return out


def key_numbers(case: Case, solved: dict) -> list[float]:
    vals = [case.request["budget_usd"], case.request["secondary_limit_pct"], solved["unallocated_budget_usd"], 100.0]
    vals += [a["allocation_usd"] for a in solved["allocations"]]
    for c in solved["candidates"]:
        vals += [c[k] for k in ("spend_usd", "qualifying_outcomes", "cost_per_outcome", "primary_value", "scope_cap_usd",
                                "ad_cap_usd", "secondary_rate_pct", "secondary_numerator", "secondary_denominator")]
        vals += list((c.get("projection") or {}).values())
    return list(dict.fromkeys(float(v) for v in vals if v is not None))


def ungrounded(texts: list[str], seen: set[float], keys: list[float]) -> list[str]:
    """Decimal or money-sized figures that match neither a tool result nor a simple combination of two."""
    derived = set(seen)
    for a in keys:
        for b in keys:
            derived |= {a - b, a + b}
            if b:
                derived |= {a / b, 100 * a / b, 100 * (a - b) / b, 100 * (b - a) / b}
    bad = []
    for text in texts:
        for value, places in numbers(text):
            if places == 0 and value <= 31:
                continue  # small counts, days and list positions
            if not any(abs(value - d) <= 0.5 * 10 ** -places + 1e-6 for d in derived):
                bad.append(f"{value:g}")
    return list(dict.fromkeys(bad))


def review_comparisons(case: Case, solved: dict, comparisons: list[dict], feasibility: dict | None) -> list[str]:
    issues, analyzed = [], set()
    tests: dict[str, set] = {}
    for d in case.deliveries.values():
        for a in d["ab"]:
            tests.setdefault(a["comparison_id"], set()).add(a["arm_id"])
    for comp in comparisons:
        if comp["status"] == "analyzed":
            cid = comp.get("comparison_id")
            if cid not in tests:
                issues.append(f"{cid} is not a completed comparison in this case")
                continue
            analyzed.add(cid)
            if set(comp["arms"]) != tests[cid]:
                issues.append(f"{cid}: arms must be the recorded IDs {sorted(tests[cid])}")
            extra = [k for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline") if k in comp]
            if extra:
                issues.append(f"{cid}: {extra} belong only to a proposed comparison")
            if not comp.get("finding"):
                issues.append(f"{cid}: an analyzed comparison needs a finding")
            continue
        if comp.get("comparison_id") is not None:
            issues.append("a proposed comparison must have comparison_id null")
        if not comp.get("decision_rule"):
            issues.append("a proposed comparison needs a decision_rule on both metrics")
        if len(comp["arms"]) != 2:
            issues.append("propose exactly two arms")
        if "estimated_cost_usd" in comp or "fits_budget" in comp:
            if not feasibility:
                issues.append("run check_test_feasibility after the final allocation before stating test cost or fit")
            elif any(k in comp and comp[k] != feasibility.get(k) for k in
                     ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline")):
                issues.append(f"test cost fields differ from the last check_test_feasibility result: {feasibility}")
    for cid in sorted(set(tests) - analyzed):
        issues.append(f"{cid} is a completed comparison in this case; report it as analyzed")
    return issues


VISUAL = re.compile(r"\d\d:\d\d|image|still|scene|shot|frame|video|opening|photo|artwork|visual|gallery|card")


def review_creative(case: Case, recommendations: list[dict], sources: set[str], inspected: list[str]) -> list[str]:
    issues = []
    for rec in recommendations:
        ad = rec.get("ad_variant_id")
        if ad is not None and ad not in case.ads:
            issues.append(f"creative recommendation names unknown ad {ad}")
        elif ad is not None and case.ads[ad]["ad_source"] == "peer":
            issues.append(f"{ad} is a peer ad; recommend a change to a client ad and cite the peer as evidence")
        if rec.get("source_id") and rec["source_id"] not in sources:
            issues.append(f"creative source {rec['source_id']} is not visible to this case")
        for limit in case.limits:
            if limit["limit_id"] == rec.get("source_id"):
                live = case.in_force_limit(limit["scope_id"], limit["ad_id"])
                if not live or live["limit_id"] != limit["limit_id"]:
                    issues.append(f"{limit['limit_id']} is not the note in force at the cutoff"
                                  + (f"; the condition in force is in {live['limit_id']}" if live else "")
                                  + ". Cite the note that sets the condition you apply")
        if VISUAL.search(f"{rec.get('element', '')} {rec.get('reference') or ''}".lower()) and not inspected:
            has_media = any(a["media_path"] for a in case.ads.values())
            if has_media:
                issues.append("a visual recommendation needs inspect_creative first")
    return issues


def review(case: Case, solved: dict | None, draft: dict, session: dict) -> list[str]:
    """Problems the model must fix before the plan is accepted."""
    if solved is None:
        return ["Call allocate_budget successfully before submitting."]
    sources = visible_sources(case)
    issues = [f"evidence source {n['source_id']} is not a record visible to this case"
              for n in draft["evidence_notes"] if n["source_id"] not in sources]
    issues += review_comparisons(case, solved, draft["comparisons"], session.get("feasibility"))
    issues += review_creative(case, draft["creative_recommendations"], sources, session["inspected"])
    rationale = draft["rationale"]
    for ad in dict.fromkeys(a["ad_variant_id"] for a in solved["allocations"]):
        if ad not in rationale.lower():
            issues.append(f"the rationale must name funded {ad}")
    if len(rationale.split()) > 130:
        issues.append("shorten the rationale to 130 words or fewer")
    if not issues and not session.get("numbers_warned"):
        texts = [rationale] + [c.get("finding") or "" for c in draft["comparisons"]]
        bad = ungrounded(texts, session["seen_numbers"], key_numbers(case, solved))
        if bad:
            session["numbers_warned"] = True
            issues.append(f"these figures match no tool result: {bad}. Correct them, or resubmit unchanged if each is a "
                          "right calculation from the records")
    return issues


def compose(case: Case, solved: dict, draft: dict) -> dict:
    refs = base_evidence(case, solved)
    have = {r["source_id"]: r for r in refs}
    for note in draft["evidence_notes"]:
        known = have.get(note["source_id"])
        if known is None:
            refs.append({"source_id": note["source_id"], "detail": note["detail"]})
            have[note["source_id"]] = refs[-1]
        elif note["detail"] not in known["detail"]:
            known["detail"] += " " + note["detail"]
    return {
        "case_id": case.id, "allocations_json": solved["allocations"],
        "unallocated_budget_usd": solved["unallocated_budget_usd"],
        "decision_metrics_json": decision_metrics(case, solved),
        "creative_recommendations_json": draft["creative_recommendations"],
        "comparisons_json": draft["comparisons"], "evidence_refs_json": refs,
        "rationale": " ".join(draft["rationale"].split()),
    }
