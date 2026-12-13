"""Evaluates a run in two layers and writes evaluation.md and usage_report.md.

    python code/evaluation/main.py                 checks and model review of output.csv
    python code/evaluation/main.py --no-judge      checks only, no model calls
    python code/evaluation/main.py --samples       also scores output_samples.csv against the worked plans
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parent
sys.path[:0] = [str(HERE), str(CODE)]
import checks  # noqa: E402
from campaign_agent import runner  # noqa: E402  (only the Claude transport is shared with the agent)

GRADES = ("evidence", "reasoning", "decision")


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def load_trace(folder: Path, case_id: str) -> dict | None:
    path = folder / f"{case_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def trace_summary(trace: dict | None) -> list[str]:
    if not trace:
        return []
    out = []
    for s in trace["attempts"][-1]["steps"]:
        if "tool" in s and s["tool"] != "submit_plan":
            out.append(f"{s['tool']} {json.dumps(s['input'], ensure_ascii=False)}" if s["input"] else s["tool"])
    return out


def judge_batch(raw, batch: list[dict], traces: dict, problems: dict, model: str) -> tuple[dict, dict]:
    cases = []
    for row in batch:
        cid = row["case_id"]
        req = {k: v for k, v in raw.requests[cid].items() if v}
        plan = {k: json.loads(row[k]) if k.endswith("_json") else row[k] for k in checks.HEADER if k != "decision_metrics_json"}
        cases.append({"request": req, "visible_evidence": checks.evidence_digest(raw, cid), "agent_trace": trace_summary(traces[cid]),
                      "recomputed_facts": {"rule_violations": [p[2] for p in problems[cid]]}, "submitted_plan": plan})
    prompt = "Review these plans.\n\n" + json.dumps(cases, ensure_ascii=False)
    spent = defaultdict(Counter)
    for _ in range(3):
        events, err = runner.claude(prompt, CODE / "prompts" / "judge_system.md", model, [], 600)
        result = next((e for e in reversed(events) if e.get("type") == "result"), {})
        for name, used in runner.usage_of(result).items():
            spent[name].update(used)
        match = re.search(r"\[.*\]", str(result.get("result", "")), re.S)
        try:
            verdicts = {v["case_id"]: v for v in json.loads(match.group(0))}
            if set(verdicts) == {r["case_id"] for r in batch}:
                return verdicts, spent
        except (AttributeError, ValueError, KeyError, TypeError):
            pass
    raise RuntimeError(f"judge gave no usable verdict for {[r['case_id'] for r in batch]}: {err or result.get('result')}")


def judge_all(raw, rows, traces, problems, args) -> dict:
    """A small model screens every plan. A stronger model decides each plan that the screen failed.
    Verdicts are cached with the plan they judged, so a rerun only reviews changed plans."""
    cache_path = args.work / "judge_verdicts.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() and not args.fresh else {}
    fingerprint = {r["case_id"]: json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows}
    # Only a changed plan loses its verdict. Cases outside this run keep theirs.
    cache = {c: v for c, v in cache.items() if fingerprint.get(c, v["plan"]) == v["plan"]}
    screen = [r for r in rows if r["case_id"] not in cache]
    review_rows(raw, screen, args.model, "screen", cache, cache_path, fingerprint, traces, problems, args)
    flagged = [r for r in rows if (c := cache.get(r["case_id"])) and "second" not in c
               and any(c["screen"].get(g) != "pass" for g in GRADES)]
    review_rows(raw, flagged, args.second_model, "second", cache, cache_path, fingerprint, traces, problems, args)
    waiting = {r["case_id"] for r in flagged if "second" not in cache[r["case_id"]]}
    return {c: dict(v, verdict=v.get("second") or v["screen"]) for c, v in cache.items() if c not in waiting}


def review_rows(raw, todo, model, stage, cache, cache_path, fingerprint, traces, problems, args) -> None:
    batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
    print(f"{stage}: {len(todo)} plans to review with {model} in {len(batches)} batches", flush=True)
    with ThreadPoolExecutor(args.workers) as pool:
        jobs = [pool.submit(judge_batch, raw, b, traces, problems, model) for b in batches]
        for n, job in enumerate(jobs, 1):
            try:
                verdicts, usage = job.result()
            except Exception as exc:
                print(f"batch {n} failed: {exc}", flush=True)
                continue
            for i, (cid, v) in enumerate(verdicts.items()):
                entry = cache.setdefault(cid, {"plan": fingerprint[cid], "usage": []})
                entry[stage] = v
                entry["usage"].append(usage if i == 0 else {})
            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
            print(f"{stage} batch {n}/{len(batches)} done", flush=True)


def score_samples(raw, args) -> list[str]:
    """Compares the agent's sample plans with the worked plans, number by number."""
    path = args.repo / "output_samples.csv"
    if not path.exists():
        return ["No output_samples.csv. Run `python code/main.py --samples` first."]
    want = {r["case_id"]: r for r in read_csv(args.dataset / "sample_output.csv")}
    got = read_csv(path)
    same_plan = metric_ok = metric_n = comp_ok = comp_n = 0
    misses = []
    for r in got:
        w = want[r["case_id"]]

        def lines(x):
            return sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(x["allocations_json"]))

        if lines(r) == lines(w) and float(r["unallocated_budget_usd"]) == float(w["unallocated_budget_usd"]):
            same_plan += 1
        else:
            misses.append(f"{r['case_id']}: {lines(r)} against {lines(w)}")
        mine = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in json.loads(r["decision_metrics_json"])}
        for m in json.loads(w["decision_metrics_json"]):
            metric_n += 1
            g = mine.get((m["ad_variant_id"], m["scope"]["scope_id"]))
            metric_ok += bool(g) and all(g[k][f] == m[k][f] for k, f in (
                ("primary", "value"), ("primary", "status"), ("secondary", "value"), ("secondary", "status"), ("secondary", "meets_limit")))
        statuses = Counter(c["status"] for c in json.loads(w["comparisons_json"]))
        if statuses:
            comp_n += 1
            comp_ok += not statuses - Counter(c["status"] for c in json.loads(r["comparisons_json"]))
    out = [f"- Allocation and unallocated budget identical to the worked plan: **{same_plan} of {len(got)}**",
           f"- Metric rows with the same value, status and limit result: **{metric_ok} of {metric_n}**",
           f"- Cases that contain every kind of comparison the worked plan has: **{comp_ok} of {comp_n}**"]
    return out + [f"- Miss: {m}" for m in misses]


def usage_tables(traces: dict[str, dict], judged: dict, n_requests: int) -> str:
    agent, calls, seconds = defaultdict(Counter), 0, 0.0
    retries = 0
    for t in traces.values():
        retries += len(t["attempts"]) - 1
        for a in t["attempts"]:
            calls += a["model_calls"]
            seconds += a["seconds"]
            for model, u in a["usage"].items():
                agent[model].update(u)
    judge = defaultdict(Counter)
    for v in judged.values():
        for used in v["usage"]:
            for model, u in used.items():
                judge[model].update(u)

    def block(usage, title):
        rows = [f"### {title}", "", "| Provider | Model | Uncached input | Cache write | Cache read | Output | Total tokens | Cost (USD) |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        total = Counter()
        for model, u in sorted(usage.items()):
            total.update(u)
            rows.append(line("Anthropic", model, u))
        return rows + [line("**All**", "", total), ""], total

    def tokens(u):
        return sum(u[k] for k in ("input", "cache_write", "cache_read", "output"))

    def line(provider, model, u):
        return (f"| {provider} | {model} | {u['input']:,.0f} | {u['cache_write']:,.0f} | {u['cache_read']:,.0f} | "
                f"{u['output']:,.0f} | {tokens(u):,.0f} | {u['cost_usd']:.2f} |")

    a_rows, a = block(agent, "Agent run that produced output.csv")
    j_rows, j = block(judge, "Evaluator's model review (separate from the agent run)")
    inputs = a["input"] + a["cache_write"] + a["cache_read"]
    head = ["# Token usage and cost", "", "Counts are read from the traces in `traces/`. They cover every attempt, including failed ones.",
            "Costs are list-price equivalents reported by the Claude CLI. The run used a Claude login, so no invoice exists to compare with.", "",
            "## Agent run", "", "| Measure | Value |", "| --- | ---: |", f"| Requests | {n_requests} |", f"| Model calls | {calls:,} |",
            f"| Case restarts | {retries} |", f"| Input tokens (cached and uncached) | {inputs:,.0f} |", f"| Output tokens | {a['output']:,.0f} |",
            f"| Total tokens | {tokens(a):,.0f} |", f"| Average tokens per request | {tokens(a) / n_requests:,.0f} |",
            f"| Estimated total cost | ${a['cost_usd']:.2f} |", f"| Estimated cost per request | ${a['cost_usd'] / n_requests:.4f} |",
            f"| Average time per request, including pauses for the usage limit | {seconds / n_requests:.0f} s |", ""]
    return "\n".join(head + ["## Per model", ""] + a_rows + j_rows + [
        "## Overall", "", f"Agent and evaluator together: {tokens(a) + tokens(j):,.0f} tokens, ${a['cost_usd'] + j['cost_usd']:.2f}.", ""])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", type=Path, default=CODE.parent)
    ap.add_argument("--dataset", type=Path, default=CODE.parent / "dataset")
    ap.add_argument("--output", type=Path, default=None)
    ap.add_argument("--traces", type=Path, default=CODE / "traces")
    ap.add_argument("--work", type=Path, default=HERE, help="where reports are written")
    ap.add_argument("--model", default="haiku", help="screens every plan")
    ap.add_argument("--second-model", default="sonnet", help="decides plans that the screen failed")
    ap.add_argument("--usage-ceiling", type=float, default=0.85)
    ap.add_argument("--batch", type=int, default=5)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--samples", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="review every plan again")
    args = ap.parse_args()
    runner.METER.ceiling = args.usage_ceiling
    raw = checks.Raw(args.dataset)
    output = args.output or args.repo / "output.csv"
    with open(output, "rb") as fh:
        blob = fh.read()
    rows = read_csv(output)
    traces = {r["case_id"]: load_trace(args.traces, r["case_id"]) for r in rows}

    expected = [r["case_id"] for r in read_csv(args.dataset / "marketing_requests.csv")]
    file_checks = {
        "Header matches the contract": blob.split(b"\n", 1)[0].decode("utf-8") == ",".join(checks.HEADER),
        "One row per scored request": Counter(r["case_id"] for r in rows) == Counter(expected),
        "LF line endings, no carriage returns": b"\r" not in blob,
        "Every row has a trace": all(traces.values()),
    }
    problems = {r["case_id"]: checks.check_plan(raw, r, traces[r["case_id"]]) for r in rows}
    judged = {} if args.no_judge else judge_all(raw, rows, traces, problems, args)

    lines, tally = [], Counter()
    by_check = Counter((p[0], p[1]) for ps in problems.values() for p in ps)
    grade_fail = Counter()
    for r in rows:
        cid = r["case_id"]
        v = judged.get(cid, {}).get("verdict")
        reasons = [f"{p[1]}: {p[2]}" for p in problems[cid]]
        failed = [g for g in GRADES if v and v.get(g) != "pass"]
        grade_fail.update(failed)
        if failed:
            reasons.append(f"review ({', '.join(failed)}): {v['reason']}")
        verdict = "FAIL" if reasons else ("PASS" if v else "PASS (checks only)")
        tally[verdict] += 1
        note = "; ".join(reasons) or (v["reason"] if v else "All recomputed checks hold.")
        steps = (v or {}).get("steps") or ", ".join(s.split(" ")[0] for s in trace_summary(traces[cid]))
        cells = [cid, verdict, note, steps]
        lines.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in cells) + " |")
    doc = ["# Evaluation of the scored run", "",
           "Each plan passes two layers. `checks.py` recomputes budget, eligibility, caps, limits, metrics, citations and retrieval from the "
           "raw files with its own code. A small model then reviews evidence choice, reasoning and decision. A stronger model decides "
           "each plan that the small one failed. A case passes only if both layers pass.",
           "", "The second opinion is asked only for failed plans, so it can clear a false alarm but not find a miss. "
           "The reviewers are models from the same family as the agent and do not see the images, so this is an added opinion on creative "
           "claims, not proof of them.", "", "## Summary", "",
           *(f"- {k}: **{n}**" for k, n in tally.most_common()),
           *([f"- Plans the screening model failed: {sum('second' in v for v in judged.values())}. "
              f"The second model cleared {sum('second' in v and all(v['second'].get(g) == 'pass' for g in GRADES) for v in judged.values())} of them"]
             if judged else []),
           *(f"- Review grade `{g}` failed: {grade_fail[g]}" for g in GRADES if judged),
           *(f"- Check `{a} / {b}` failed: {n}" for (a, b), n in by_check.most_common()),
           *(f"- {k}: {'yes' if ok else '**no**'}" for k, ok in file_checks.items()), ""]
    if args.samples:
        doc += ["## Sample requests against the worked plans", "", *score_samples(raw, args), ""]
    notes = HERE / "findings.md"
    if notes.exists():
        doc += [notes.read_text(encoding="utf-8").strip(), ""]
    doc += ["## Verdict per case", "", "| Case | Verdict | Reason | Deciding steps |", "| --- | --- | --- | --- |", *lines, ""]
    (args.work / "evaluation.md").write_text("\n".join(doc), encoding="utf-8", newline="\n")
    done = {c: t for c, t in traces.items() if t}
    (args.work / "usage_report.md").write_text(usage_tables(done, judged, len(rows)), encoding="utf-8", newline="\n")
    print("\n".join(doc[:doc.index("## Verdict per case")]))
    return 0 if set(tally) <= {"PASS", "PASS (checks only)"} and all(file_checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
