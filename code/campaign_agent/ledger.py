"""Turns raw counts into comparable metrics. One row per (ad, scope), pooled over its deliveries."""
from __future__ import annotations

import math

from .data import Case


def outcome_snapshots(case: Case, d: dict) -> list[dict]:
    return [o for o in d["outcomes"] if o["event"] == case.request["success_event"]]


def needs_choice(case: Case, d: dict) -> bool:
    """Several visible snapshots compete. Their wording, not their date alone, says which governs."""
    return len(outcome_snapshots(case, d)) > 1


def choose_outcome(case: Case, d: dict, overrides: dict) -> dict | None:
    rows = outcome_snapshots(case, d)
    if d["delivery_id"] in overrides:
        rows = [r for r in rows if r["report_id"] == overrides[d["delivery_id"]]]
    return rows[-1] if rows else None


def choose_secondary(d: dict, metric: str) -> dict | None:
    rows = [s for s in d["secondary"] if s["metric"] == metric]
    return rows[-1] if rows else None


def passes(value: float | None, operator: str, limit: float) -> bool | None:
    if value is None:
        return None
    return value <= limit + 1e-9 if operator == "<=" else value >= limit - 1e-9


def rate(numerator, denominator) -> float | None:
    return None if numerator is None or not denominator else 100.0 * numerator / denominator


def primary_value(objective: str, spend, outcomes, unit_value):
    """(value, unit, status) in the request's own objective."""
    if outcomes is None:
        return None, "count" if objective == "max_confirmed_outcomes" else "USD", "pending"
    if objective == "max_confirmed_outcomes":
        return outcomes, "count", "confirmed"
    if objective == "net_value":
        if unit_value is None:
            return None, "USD", "unavailable"
        return outcomes * unit_value - spend, "USD", "confirmed"
    return (spend / outcomes, "USD", "confirmed") if outcomes else (None, "USD", "unavailable")


def unit_value(case: Case, ad_id: str, values_by_ad: dict) -> float | None:
    if ad_id in values_by_ad:
        return float(values_by_ad[ad_id])
    base = case.request["outcome_value_usd"]
    return None if base is None else base - (case.request["incentive_cost_usd"] or 0.0)


def pool(case: Case, deliveries: list[dict], overrides: dict, worst_case: dict, values_by_ad: dict) -> dict:
    """Pool deliveries of one ad. Any pending part keeps the whole metric pending."""
    req = case.request
    spend = round(sum(d["spend_usd"] for d in deliveries), 2)
    outs = [choose_outcome(case, d, overrides) for d in deliveries]
    secs = [choose_secondary(d, req["secondary_metric"]) for d in deliveries]
    outcomes = None if any(o is None or o["count"] is None for o in outs) else sum(o["count"] for o in outs)
    num = den = None
    sec_status = "unavailable"
    if all(s is not None for s in secs):
        den = sum(s["denominator"] or 0 for s in secs)
        parts = []
        for d, s in zip(deliveries, secs):
            bound = worst_case.get(d["delivery_id"]) if s["numerator"] is None else None
            parts.append(s["numerator"] if bound is None else int(bound))
        bounded = any(s["numerator"] is None for s in secs)
        if None in parts:
            sec_status = "pending"
        else:
            num = sum(parts)
            sec_status = ("worst_case" if bounded else "confirmed") if den else "unavailable"
    sec_value = rate(num, den)
    ad_id = deliveries[0]["ad_id"]
    value, unit, status = primary_value(req["objective"], spend, outcomes, unit_value(case, ad_id, values_by_ad))
    return {
        "ad_id": ad_id, "scope_id": deliveries[0]["scope_id"],
        "delivery_ids": [d["delivery_id"] for d in deliveries],
        "spend_usd": spend, "qualifying_outcomes": outcomes,
        "cost_per_outcome": round(spend / outcomes, 4) if outcomes else None,
        "primary_value": None if value is None else round(value, 4), "primary_unit": unit, "primary_status": status,
        "secondary_numerator": num, "secondary_denominator": den,
        "secondary_rate_pct": None if sec_value is None else round(sec_value, 4),
        "secondary_status": sec_status,
        "meets_limit": passes(sec_value, req["secondary_operator"], req["secondary_limit_pct"]),
        "outcome_report_ids": [o["report_id"] for o in outs if o],
        "secondary_report_ids": [s["report_id"] for s in secs if s],
        "secondary_settles_on": max((s["settles_on"] for s in secs if s and s["settles_on"]), default=None),
        "outcome_settles_on": max((o["settles_on"] for o in outs if o and o["settles_on"]), default=None),
    }


def build(case: Case, overrides=None, worst_case=None, values_by_ad=None, eligible_only=True) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for d in case.deliveries.values():
        if d["scope_id"] not in case.scopes:
            continue  # reference delivery
        if eligible_only and not case.scopes[d["scope_id"]]["eligible"]:
            continue
        groups.setdefault((d["ad_id"], d["scope_id"]), []).append(d)
    return [pool(case, ds, overrides or {}, worst_case or {}, values_by_ad or {}) for ds in groups.values()]


def rate_ratio_interval(x_a, spend_a, x_b, spend_b) -> dict | None:
    """95% interval for (outcomes per dollar in B) / (outcomes per dollar in A), Poisson counts."""
    if not x_a or not x_b:
        return None
    log_ratio = math.log((x_b / spend_b) / (x_a / spend_a))
    half = 1.96 * math.sqrt(1 / x_a + 1 / x_b)
    lo, hi = math.exp(log_ratio - half), math.exp(log_ratio + half)
    return {"ratio": round(math.exp(log_ratio), 3), "low": round(lo, 3), "high": round(hi, 3),
            "excludes_no_difference": not lo <= 1 <= hi}


def experiments(case: Case, overrides=None) -> list[dict]:
    tests: dict[str, dict] = {}
    for d in case.deliveries.values():
        for row in d["ab"]:
            arm = tests.setdefault(row["comparison_id"], {}).setdefault(row["arm_id"], {"notes": [], "deliveries": []})
            arm["deliveries"].append(d)
            arm["notes"].append({"delivery_id": d["delivery_id"], "scope_id": d["scope_id"],
                                 "eligible_scope": case.scopes[d["scope_id"]]["eligible"],
                                 "assignment_method": row["assignment_method"],
                                 "changed_element": row["changed_element"], "held_fixed": row["held_fixed"],
                                 "reported_on": row["reported_on"]})
    out = []
    for cid, arms in tests.items():
        entry = {"comparison_id": cid, "arms": {}}
        pooled = {}
        for aid, arm in sorted(arms.items()):
            per = [pool(case, [d], overrides or {}, {}, {}) for d in arm["deliveries"]]
            pooled[aid] = pool(case, arm["deliveries"], overrides or {}, {}, {})
            entry["arms"][aid] = {"per_delivery": per, "design_notes": arm["notes"],
                                  "pooled_if_the_notes_allow_it": pooled[aid] if len(per) > 1 else None}
        if len(pooled) == 2:
            a, b = (pooled[k] for k in sorted(pooled))
            entry["arm_02_vs_arm_01_outcomes_per_dollar"] = rate_ratio_interval(
                a["qualifying_outcomes"], a["spend_usd"], b["qualifying_outcomes"], b["spend_usd"])
        out.append(entry)
    return out
