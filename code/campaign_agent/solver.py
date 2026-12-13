"""Budget arithmetic. The model decides which rules apply; this module applies them exactly."""
from __future__ import annotations

import math

from . import ledger
from .data import Case

EPS = 1e-6


class RuleError(ValueError):
    """The requested rules are incomplete or contradict the records. The message goes to the model."""


def _plain(text: str) -> str:
    """Letters and digits only, so quotation marks and spacing do not matter."""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _check_references(case: Case, rules: dict) -> None:
    pairs = {(d["ad_id"], d["scope_id"]) for d in case.deliveries.values()}
    ads = {p[0] for p in pairs}
    for ex in rules.get("exclusions", []):
        if ex["ad_id"] not in ads:
            raise RuleError(f"exclusion names {ex['ad_id']}, which has no delivery in this case")
        if ex.get("scope_id") and ex["scope_id"] not in case.scopes:
            raise RuleError(f"exclusion names unknown scope {ex['scope_id']}")
        live = [l["reason"] for l in case.limits if (case.in_force_limit(l["scope_id"], l["ad_id"]) or {}).get("limit_id") == l["limit_id"]]
        if not any(_plain(ex["condition_quote"]) in _plain(text) for text in [case.request["question"], *live]):
            raise RuleError(f"the condition quoted for {ex['ad_id']} is not in the request or an in-force limit note. Copy the "
                            "exact words, or drop the exclusion if no record sets such a condition")
    for cap in rules.get("shared_caps", []):
        missing = [a for a in cap["ad_ids"] if a not in ads]
        if missing:
            raise RuleError(f"shared cap names ads without deliveries: {missing}")
    known = {(d["delivery_id"], o["report_id"]) for d in case.deliveries.values()
             for o in ledger.outcome_snapshots(case, d)}
    for did, rid in rules.get("governing_reports", {}).items():
        if (did, rid) not in known:
            raise RuleError(f"{rid} is not a visible {case.request['success_event']} report for {did}")


def _require_governing_reports(case: Case, overrides: dict) -> None:
    open_ = [d["delivery_id"] for d in case.deliveries.values()
             if case.scopes.get(d["scope_id"], {}).get("eligible") and ledger.needs_choice(case, d)
             and d["delivery_id"] not in overrides]
    if open_:
        raise RuleError(f"these deliveries have several outcome snapshots, read their definitions and "
                        f"name the governing report for each in governing_reports: {open_}")


def _score(case: Case, row: dict, values: dict) -> float:
    """Return per historical dollar in the client's objective. Higher is better."""
    per_dollar = row["qualifying_outcomes"] / row["spend_usd"]
    if case.request["objective"] == "net_value":
        return per_dollar * ledger.unit_value(case, row["ad_id"], values) - 1
    return per_dollar


def solve(case: Case, rules: dict) -> dict:
    rules = {k: v for k, v in rules.items() if v not in (None, [], {})}
    overrides = rules.get("governing_reports", {})
    worst = rules.get("pending_worst_case_numerators", {})
    values = rules.get("value_per_outcome_by_ad", {})
    _check_references(case, rules)
    _require_governing_reports(case, overrides)
    req = case.request
    rows = ledger.build(case, overrides, worst, values)
    blocks = {(b["ad_id"], b["scope_id"]): b for b in rules.get("fixed_blocks", [])}
    if req["objective"] == "net_value" and not blocks:
        for r in rows:
            if ledger.unit_value(case, r["ad_id"], values) is None:
                raise RuleError(f"net_value needs a value per outcome for {r['ad_id']}: value_per_outcome_by_ad")

    verdicts = []
    for r in rows:
        why = []
        scope = case.scopes[r["scope_id"]]
        limit = case.in_force_limit(r["scope_id"], r["ad_id"])
        for ex in rules.get("exclusions", []):
            if ex["ad_id"] == r["ad_id"] and ex.get("scope_id") in (None, "", r["scope_id"]):
                why.append(f"excluded by you: {ex['reason']}")
        if r["qualifying_outcomes"] is None:
            why.append(f"qualifying outcomes pending until {r['outcome_settles_on']}")
        elif r["qualifying_outcomes"] == 0:
            why.append("zero settled qualifying outcomes, so no supported cost per outcome")
        elif r["qualifying_outcomes"] < rules.get("min_confirmed_outcomes", 0):
            why.append(f"{r['qualifying_outcomes']} confirmed outcomes, below the required {rules['min_confirmed_outcomes']}")
        if r["meets_limit"] is None:
            why.append(f"{req['secondary_metric']} {r['secondary_status']}, settles {r['secondary_settles_on']}")
        elif not r["meets_limit"]:
            why.append(f"{req['secondary_metric']} {r['secondary_rate_pct']:.2f}% breaks "
                       f"{req['secondary_operator']}{req['secondary_limit_pct']:g}%")
        for g in rules.get("extra_guardrails", []):
            s = [ledger.choose_secondary(case.deliveries[d], g["metric"]) for d in r["delivery_ids"]]
            ok = None
            if all(x and x["numerator"] is not None for x in s):
                ok = ledger.passes(ledger.rate(sum(x["numerator"] for x in s), sum(x["denominator"] for x in s)),
                                   g["operator"], g["limit_pct"])
            if not ok:
                why.append(f"extra guardrail {g['metric']} {'fails' if ok is False else 'is not settled'}")
        if scope["max_spend_usd"] is not None and scope["max_spend_usd"] <= 0:
            why.append("scope spend cap is $0")
        if limit and limit["max_spend_usd"] is not None and limit["max_spend_usd"] <= 0:
            why.append(f"ad cap is $0 ({limit['limit_id']})")
        if blocks and (r["ad_id"], r["scope_id"]) not in blocks:
            why.append("no signed block offered")
        row = dict(r, scope_cap_usd=scope["max_spend_usd"], ad_cap_usd=limit and limit["max_spend_usd"],
                   ad_limit_id=limit and limit["limit_id"], blocked_because=why)
        if blocks and (r["ad_id"], r["scope_id"]) in blocks and r["qualifying_outcomes"]:
            row["projection"] = _project(case, row, blocks[(r["ad_id"], r["scope_id"])], values)
            if row["projection"]["objective_value"] <= 0:
                why.append("projected value is not positive")
        if not why:
            row["score_per_dollar"] = round(_score(case, r, values), 6) if not blocks else None
            if not blocks and req["objective"] == "net_value" and row["score_per_dollar"] <= 0:
                why.append("historical net value is not positive")
        verdicts.append(row)

    budget = req["budget_usd"]
    usable = [v for v in verdicts if not v["blocked_because"]]
    allocations, steps = [], []
    if blocks:
        fits = [v for v in usable if v["projection"]["price_usd"] <= budget + EPS
                and v["projection"]["price_usd"] <= _cap(v) + EPS]
        fits.sort(key=lambda v: (-v["projection"]["objective_value"], v["projection"]["price_usd"]))
        if fits:
            v = fits[0]
            allocations = [_line(v, v["projection"]["price_usd"])]
            steps.append(f"{v['ad_id']} in {v['scope_id']} has the best whole-block projection")
    else:
        left, room = budget, {s: (c["max_spend_usd"] if c["max_spend_usd"] is not None else math.inf)
                              for s, c in case.scopes.items()}
        shared = [dict(c, left=float(c["cap_usd"])) for c in rules.get("shared_caps", [])]
        for v in sorted(usable, key=lambda v: (-v["score_per_dollar"], v["secondary_rate_pct"]
                                               * (1 if req["secondary_operator"] == "<=" else -1))):
            options = {"remaining budget": left, "scope room": room[v["scope_id"]],
                       "ad cap": v["ad_cap_usd"] if v["ad_cap_usd"] is not None else math.inf}
            for c in shared:
                if v["ad_id"] in c["ad_ids"]:
                    options["shared cap"] = c["left"]
            binding = min(options, key=options.get)
            amount = round(options[binding], 2)
            if amount <= EPS:
                steps.append(f"{v['ad_id']} in {v['scope_id']} qualifies but gets $0: no {binding}")
                continue
            allocations.append(_line(v, amount))
            steps.append(f"{v['ad_id']} in {v['scope_id']} gets ${amount:g}, bound by {binding}")
            left -= amount
            room[v["scope_id"]] -= amount
            for c in shared:
                if v["ad_id"] in c["ad_ids"]:
                    c["left"] -= amount
    total = round(sum(a["allocation_usd"] for a in allocations), 2)
    return {"allocations": allocations, "unallocated_budget_usd": _num(budget - total),
            "steps": steps, "candidates": verdicts, "rules": rules}


def _cap(v: dict) -> float:
    return min(x if x is not None else math.inf for x in (v["scope_cap_usd"], v["ad_cap_usd"]))


def _num(x: float):
    x = round(x, 2)
    return int(x) if x == int(x) else x


def _line(v: dict, amount: float) -> dict:
    return {"ad_variant_id": v["ad_id"], "scope": {"scope_id": v["scope_id"]}, "allocation_usd": _num(amount)}


def _project(case: Case, row: dict, block: dict, values: dict) -> dict:
    price = float(block["price_usd"])
    count = math.floor(price * row["qualifying_outcomes"] / row["spend_usd"] + 1e-9)
    out = {"price_usd": _num(price), "projected_outcomes": count}
    objective = case.request["objective"]
    if objective == "net_value":
        gross = block.get("contribution_per_outcome_usd")
        if gross is None:
            gross = values.get(row["ad_id"], case.request["outcome_value_usd"])
        if gross is None:
            raise RuleError(f"fixed block for {row['ad_id']} needs contribution_per_outcome_usd (before incentives)")
        net = float(gross) - (case.request["incentive_cost_usd"] or 0.0)
        out.update(contribution_before_incentive_usd=float(gross), net_contribution_per_outcome_usd=round(net, 4),
                   objective_value=round(count * net - price, 2))
    elif objective == "cost_per_outcome":
        out["objective_value"] = round(count / price, 6)
    else:
        out["objective_value"] = count
    return out


def test_feasibility(budget_left: float, media_per_arm: float, arms: int = 2, one_time_fee: float = 0,
                     total_cost: float | None = None, needed_per_arm: int | None = None,
                     available_per_arm: int | None = None, per_arm_per_day: int | None = None,
                     start_date: str | None = None, review_days: int = 0, result_needed_by: str | None = None) -> dict:
    from datetime import date, timedelta
    cost = total_cost if total_cost is not None else media_per_arm * arms + one_time_fee
    out = {"estimated_cost_usd": _num(cost), "available_for_test_usd": _num(budget_left),
           "fits_budget": cost <= budget_left + EPS, "surplus_or_shortfall_usd": _num(budget_left - cost)}
    if needed_per_arm is not None and available_per_arm is not None:
        out["fits_sample"] = available_per_arm >= needed_per_arm
        out["sample_per_arm_needed"], out["sample_per_arm_available"] = needed_per_arm, available_per_arm
    if needed_per_arm and per_arm_per_day and start_date:
        days = math.ceil(needed_per_arm / per_arm_per_day)
        result = date.fromisoformat(start_date) + timedelta(days=days + review_days)
        out.update(delivery_days=days, review_days=review_days, result_date=result.isoformat())
        if result_needed_by:
            out["fits_deadline"] = result <= date.fromisoformat(result_needed_by)
    out["feasible"] = all(out.get(k, True) for k in ("fits_budget", "fits_sample", "fits_deadline"))
    return out
