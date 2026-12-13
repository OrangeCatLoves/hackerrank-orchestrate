"""MCP server (stdio, standard library only) that exposes one case's evidence tools to the model."""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from campaign_agent import creative, data, ledger, plan, solver  # noqa: E402
from campaign_agent.tool_schemas import ALLOCATION_RULES, TOOLS  # noqa: E402

PLACEMENT = ("country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band")


def present(row: dict, *drop: str) -> dict:
    return {k: v for k, v in row.items() if v is not None and k not in drop}


class Session:
    def __init__(self, case_id: str, result_path: str):
        self.case = data.Case(case_id)
        self.result_path = Path(result_path)
        self.solved = None
        self.state = {"seen_numbers": set(), "inspected": [], "submissions": 0, "feasibility": None}

    # ---- evidence -------------------------------------------------------------------------------
    def read_request(self):
        c = self.case
        limits = []
        for limit in c.limits:
            live = c.in_force_limit(limit["scope_id"], limit["ad_id"])
            if live and live["limit_id"] == limit["limit_id"]:
                status = "in force"
            else:
                status = "not yet effective at the cutoff" if limit["effective_on"] > c.as_of else "superseded"
            limits.append(present(limit) | {"status_at_cutoff": status})
        used = {d["ad_id"] for d in c.deliveries.values()}
        ads = [{"ad_id": a["ad_id"], "brand": a["brand"], "source": a["ad_source"], "copy": a["ad_copy"], "cta": a["cta"],
                "media": [Path(m).name for m in a["media_path"].split("\n") if m] or None,
                "delivered_in_this_case": a["ad_id"] in used}
               for a in c.ads.values() if a["ad_id"] in used or a["ad_source"] == "peer"]
        return {"request": present(c.request), "campaign_brief": data.brief(c.request["campaign_id"]),
                "scopes": [{k: v for k, v in s.items() if k != "case_id"} for s in c.scopes.values()],
                "ad_limits": limits, "ads": ads,
                "records_withheld_because_published_after_cutoff": c.withheld}

    def query_performance(self):
        c, req, out = self.case, self.case.request, []
        for d in c.deliveries.values():
            if d["scope_id"] not in c.scopes:
                continue
            s = c.scopes[d["scope_id"]]
            row = {k: d[k] for k in ("delivery_id", "ad_id", "scope_id", "delivery_date", "impressions", "clicks", "spend_usd")}
            row["region"], row["eligible_scope"] = s["region"], bool(s["eligible"])
            row["click_through_rate_pct"] = plan.r2(ledger.rate(d["clicks"], d["impressions"]))
            row["reports"] = [present(o, "delivery_id") for o in d["outcomes"]]
            if ledger.needs_choice(c, d):
                row["note"] = "Several outcome snapshots. Decide which one governs and pass it in governing_reports."
            row["secondary_reports"] = [present(x, "delivery_id") | {
                "rate_pct": plan.r2(ledger.rate(x["numerator"], x["denominator"]))} for x in d["secondary"]]
            if d["segments"]:
                row["played_window_s"] = list(self._window(d))
                row["video_segments"] = [{
                    "id": x["segment_report_id"], "from_s": x["segment_start_ms"] / 1000, "to_s": x["segment_end_ms"] / 1000,
                    "starts": x["playbacks_at_start"], "reached_end": x["playbacks_at_end"], "cta_clicks": x["cta_clicks"],
                    "cta_clicks_per_100_starts": plan.r2(ledger.rate(x["cta_clicks"], x["playbacks_at_start"])),
                    "retention_pct": plan.r2(ledger.rate(x["playbacks_at_end"], x["playbacks_at_start"]))}
                    for x in d["segments"]]
            out.append(row)
        pooled = [{k: v for k, v in r.items() if not k.endswith("report_ids")} for r in ledger.build(c)]
        return {"secondary_rule": f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']:g}%",
                "deliveries": out, "eligible_ad_by_scope_using_latest_dated_snapshot": pooled}

    @staticmethod
    def _window(d: dict) -> tuple[float, float]:
        return d["segments"][0]["segment_start_ms"] / 1000, max(x["segment_end_ms"] for x in d["segments"]) / 1000

    def query_experiments(self):
        found = ledger.experiments(self.case)
        return {"comparisons": found, "note": None if found else "No completed comparison is recorded for this case."}

    def query_reference(self, delivery_id=None):
        c = self.case
        if not delivery_id:
            out = []
            for d in filter(None, map(c.delivery, c.peers())):
                s = c.scope_of(d)
                out.append({"delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "brand": c.ads[d["ad_id"]]["brand"],
                            "delivery_date": d["delivery_date"], "region": s["region"], "audience": s["audience"],
                            "channel": s["channel"]})
            return {"recent_peer_deliveries": out}
        d = c.delivery(delivery_id)
        if not d:
            raise ValueError(f"{delivery_id} is not a visible reference for this campaign")
        mine = [x for x in c.deliveries.values() if c.scopes.get(x["scope_id"], {}).get("eligible")]
        ref = c.scope_of(d)
        return {"reference": self._reference_view(d), "client_deliveries": [self._reference_view(x) for x in mine],
                "placement_differences": {x["delivery_id"]: [k for k in PLACEMENT if c.scope_of(x)[k] != ref[k]] for x in mine},
                "reference_has_client_success_event": any(o["event"] == c.request["success_event"] for o in d["outcomes"])}

    def _reference_view(self, d: dict) -> dict:
        c, s = self.case, self.case.scope_of(d)
        return {k: d[k] for k in ("delivery_id", "ad_id", "delivery_date", "impressions", "clicks", "interactions", "spend_usd")} | {
            "source": c.ads[d["ad_id"]]["ad_source"], "brand": c.ads[d["ad_id"]]["brand"],
            "click_through_rate_pct": plan.r2(ledger.rate(d["clicks"], d["impressions"])),
            "interaction_rate_pct": plan.r2(ledger.rate(d["interactions"], d["impressions"])),
            "placement": {k: s[k] for k in PLACEMENT}, "eligible_scope": s["eligible"],
            "reports": [present(o, "delivery_id") for o in d["outcomes"]],
            "has_secondary_metric": any(y["metric"] == c.request["secondary_metric"] for y in d["secondary"])}

    def inspect_creative(self, ad_id, delivery_id=None, start_s=None, end_s=None):
        ad, note = self.case.ads.get(ad_id), None
        if not ad:
            raise ValueError(f"unknown ad {ad_id}")
        if delivery_id:
            d = self.case.delivery(delivery_id)
            if not d or d["ad_id"] != ad_id:
                raise ValueError(f"{delivery_id} did not deliver {ad_id}")
            if d["segments"] and start_s is None and end_s is None:
                start_s, end_s = self._window(d)
                note = f"Only {creative.stamp(start_s)} to {creative.stamp(end_s)} is recorded as played in {delivery_id}."
        shots = creative.render(ad["media_path"], start_s, end_s)
        self.state["inspected"].append(ad_id)
        if not shots:
            note = "This ad has no media file. Judge the copy."
        content = [{"type": "text", "text": json.dumps({"ad_id": ad_id, "copy": ad["ad_copy"], "cta": ad["cta"], "note": note},
                                                       ensure_ascii=False)}]
        for caption, blob in shots:
            content += [{"type": "text", "text": caption},
                        {"type": "image", "data": creative.b64(blob), "mimeType": "image/jpeg"}]
        return content

    # ---- decisions ------------------------------------------------------------------------------
    def allocate_budget(self, **rules):
        unknown = set(rules) - set(ALLOCATION_RULES["properties"])
        if unknown:
            raise ValueError(f"unknown rule {sorted(unknown)}")
        self.solved = None
        self.state["feasibility"] = None
        self.solved = solver.solve(self.case, rules)
        keep = ("ad_id", "scope_id", "spend_usd", "qualifying_outcomes", "cost_per_outcome", "primary_value",
                "secondary_rate_pct", "meets_limit", "scope_cap_usd", "ad_cap_usd", "projection", "blocked_because")
        return dict(self.solved, candidates=[
            {k: c[k] for k in keep if c.get(k) not in (None, [])} for c in self.solved["candidates"]])

    def check_test_feasibility(self, media_per_arm_usd=0, one_time_fee_usd=0, total_cost_usd=None, **sample):
        if self.solved is None:
            raise ValueError("allocate the rollout budget first")
        if not media_per_arm_usd and total_cost_usd is None:
            raise ValueError("give media_per_arm_usd or total_cost_usd")
        self.state["feasibility"] = solver.test_feasibility(
            self.solved["unallocated_budget_usd"], media_per_arm_usd, 2, one_time_fee_usd, total_cost_usd, **sample)
        return self.state["feasibility"]

    def submit_plan(self, rationale, creative_recommendations=(), comparisons=(), evidence_notes=()):
        draft = {"rationale": rationale, "creative_recommendations": list(creative_recommendations),
                 "comparisons": list(comparisons), "evidence_notes": list(evidence_notes)}
        self.state["submissions"] += 1
        issues = plan.review(self.case, self.solved, draft, self.state)
        if issues:
            return {"accepted": False, "fix": issues}
        self.result_path.write_text(json.dumps({
            "row": plan.compose(self.case, self.solved, draft), "rules": self.solved["rules"],
            "steps": self.solved["steps"], "submissions": self.state["submissions"],
            "inspected": self.state["inspected"]}, ensure_ascii=False), encoding="utf-8")
        return {"accepted": True, "next": "Reply with the single word done."}

    def call(self, name: str, args: dict) -> list[dict]:
        result = getattr(self, name)(**args)
        if isinstance(result, list):
            return result
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if name != "submit_plan":
            self.state["seen_numbers"] |= {v for v, _ in plan.numbers(text.replace(":", " ").replace('"', " "))}
        return [{"type": "text", "text": text}]


def handle(session: Session, msg: dict) -> dict:
    method, params = msg["method"], msg.get("params") or {}
    if method == "initialize":
        return {"result": {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                           "serverInfo": {"name": "campaign", "version": "1.0"}}}
    if method == "tools/list":
        return {"result": {"tools": TOOLS}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/call" and params.get("name") in {t["name"] for t in TOOLS}:
        try:
            return {"result": {"content": session.call(params["name"], params.get("arguments") or {})}}
        except Exception as exc:  # the model gets the reason and can correct its call
            print(traceback.format_exc(), file=sys.stderr)
            return {"result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}}
    return {"error": {"code": -32601, "message": f"unknown method {method}"}}


def main() -> None:
    case_id, result_path, dataset = sys.argv[1:4]
    data.set_dataset(dataset)
    session = Session(case_id, result_path)
    for line in sys.stdin.buffer:
        msg = json.loads(line)
        if "id" in msg:
            reply = {"jsonrpc": "2.0", "id": msg["id"], **handle(session, msg)}
            sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
