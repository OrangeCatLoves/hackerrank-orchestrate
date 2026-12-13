"""What the model sees of each tool: name, purpose and input schema."""

STR, NUM, INT, BOOL = {"type": "string"}, {"type": "number"}, {"type": "integer"}, {"type": "boolean"}
NULLABLE_STR = {"type": ["string", "null"]}


def obj(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


def arr(items: dict) -> dict:
    return {"type": "array", "items": items}


def table(value: dict) -> dict:
    return {"type": "object", "additionalProperties": value}


def doc(schema: dict, text: str) -> dict:
    return dict(schema, description=text)


ALLOCATION_RULES = obj({
    "governing_reports": doc(table(STR), "delivery_id to outcome report_id. Required for each eligible delivery that has "
                             "several outcome snapshots."),
    "exclusions": doc(arr(obj({"ad_id": STR, "scope_id": STR, "reason": STR,
                               "condition_quote": doc(STR, "The exact words, copied from the request or an in-force limit "
                                                      "note, that set the condition this ad fails.")},
                              ["ad_id", "reason", "condition_quote"])),
                      "Ads that fail a stated condition, for example a placement clearance. Leave out ads that only fail the "
                      "secondary limit, a cap or a pending report. Those are handled for you."),
    "min_confirmed_outcomes": doc(INT, "Only if the request sets a minimum."),
    "shared_caps": doc(arr(obj({"ad_ids": arr(STR), "cap_usd": NUM}, ["ad_ids", "cap_usd"])),
                       "A cap several ads share, at its value in force at the cutoff."),
    "value_per_outcome_by_ad": doc(table(NUM), "Net value per outcome when the request states one per ad."),
    "fixed_blocks": doc(arr(obj({"ad_id": STR, "scope_id": STR, "price_usd": NUM,
                                 "contribution_per_outcome_usd": doc(NUM, "Signed contribution before the incentive.")},
                                ["ad_id", "scope_id", "price_usd"])),
                        "Whole bookings at the signed price in force. At most one is bought."),
    "extra_guardrails": doc(arr(obj({"metric": STR, "operator": {"enum": ["<=", ">="]}, "limit_pct": NUM},
                                    ["metric", "operator", "limit_pct"])),
                            "A further metric the request requires, besides its secondary metric."),
    "pending_worst_case_numerators": doc(table(INT), "delivery_id to the largest possible final numerator. Only if the "
                                         "request authorizes a worst-case check."),
})

PLAN = obj({
    "creative_recommendations": arr(obj({
        "ad_variant_id": NULLABLE_STR, "element": STR, "proposed_change": STR,
        "reference": doc(STR, "Exact timestamp, image detail or quoted line of copy."), "reason": STR, "source_id": STR},
        ["ad_variant_id", "element", "proposed_change"])),
    "comparisons": arr(obj({
        "status": {"enum": ["analyzed", "proposed"]}, "comparison_id": NULLABLE_STR,
        "arms": doc(arr(STR), "Analyzed: the recorded arm IDs only, such as arm_01. Proposed: two short arm names."),
        "varied": arr(STR), "held_fixed": arr(STR), "finding": STR, "decision_rule": STR,
        "estimated_cost_usd": NUM, "available_for_test_usd": NUM, "fits_budget": BOOL, "fits_deadline": BOOL,
        "sample_size_per_arm": INT, "timing": STR},
        ["status", "comparison_id", "arms", "varied", "held_fixed"])),
    "evidence_notes": doc(arr(obj({"source_id": STR, "detail": STR}, ["source_id", "detail"])),
                          "Extra sources that shaped the decision, each with the claim it supports."),
    "rationale": STR}, ["creative_recommendations", "comparisons", "evidence_notes", "rationale"])


def tool(name: str, description: str, schema: dict) -> dict:
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS = [
    tool("read_request", "The client's request, campaign brief, placements (scopes), spend limits with their status at the "
         "cutoff, and the ad catalog.", obj({})),
    tool("query_performance", "Every delivery in this case: spend, clicks, funnel counts, each visible outcome snapshot with "
         "its definition, secondary-metric reports, video segments, and pooled cost and limit checks.", obj({})),
    tool("query_experiments", "Completed A/B comparisons: assignment notes, changed and fixed elements, per-arm results and "
         "an uncertainty interval. Says so if there are none.", obj({})),
    tool("query_reference", "A peer or archive delivery offered as a benchmark, with a field by field comparison against the "
         "client's eligible deliveries. Omit delivery_id to list recent peer deliveries.", obj({"delivery_id": STR})),
    tool("inspect_creative", "Look at an ad's real image, gallery or video frames. Give delivery_id to see only the window "
         "that played in that delivery. Use start_s and end_s to zoom into a moment.",
         obj({"ad_id": STR, "delivery_id": STR, "start_s": NUM, "end_s": NUM}, ["ad_id"])),
    tool("allocate_budget", "Applies the rules you decided and returns the exact allocation. Eligible scopes, the secondary "
         "limit, scope caps, in-force ad caps and the budget are always enforced. Money goes to the most efficient "
         "qualifying ad first. Fails with a reason if a rule is missing. The last successful call is the plan.",
         ALLOCATION_RULES),
    tool("check_test_feasibility", "Prices a proposed test against the budget left after the last allocation, and checks "
         "sample and settlement date. Use only numbers stated in the request or in a limit note.",
         obj({"media_per_arm_usd": NUM, "one_time_fee_usd": NUM,
              "total_cost_usd": doc(NUM, "If the quote is a total for both arms."),
              "needed_per_arm": INT, "available_per_arm": INT, "per_arm_per_day": INT,
              "start_date": doc(STR, "YYYY-MM-DD"), "review_days": INT, "result_needed_by": doc(STR, "YYYY-MM-DD")})),
    tool("submit_plan", "Checks and records the plan built on the last allocation. Allocation lines, decision metrics and "
         "core citations are added for you. Returns problems to fix, or accepted.", PLAN),
]
