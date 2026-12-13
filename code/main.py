"""Entry point: writes one campaign plan per request to output.csv.

    python code/main.py                      all scored requests, resumes from finished traces
    python code/main.py --samples            the 37 sample requests, to output_samples.csv
    python code/main.py --cases case_36,case_37 --fresh
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from campaign_agent import data, plan, runner

CODE = Path(__file__).resolve().parent


def load_row(trace_dir: Path, case_id: str) -> dict | None:
    path = trace_dir / f"{case_id}.json"
    return json.loads(path.read_text(encoding="utf-8")).get("row") if path.exists() else None


def write_csv(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(plan.COLUMNS)
        for row in rows:
            writer.writerow([json.dumps(row[c], ensure_ascii=False, separators=(",", ":")) if c.endswith("_json") else row[c]
                             for c in plan.COLUMNS])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=str(data.DATASET))
    ap.add_argument("--out", default=None)
    ap.add_argument("--traces", default=None)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--usage-ceiling", type=float, default=0.85, help="pause when a Claude login window is this full")
    ap.add_argument("--cases", help="comma separated case IDs")
    ap.add_argument("--samples", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="rerun cases that already have an accepted plan")
    args = ap.parse_args()

    data.set_dataset(args.dataset)
    runner.METER.ceiling = args.usage_ceiling
    source = "sample_marketing_requests.csv" if args.samples else "marketing_requests.csv"
    everyone = list(data.requests(source))
    chosen = args.cases.split(",") if args.cases else everyone
    unknown = set(chosen) - set(everyone)
    if unknown:
        ap.error(f"not in {source}: {sorted(unknown)}")
    trace_dir = Path(args.traces or CODE / ("traces_samples" if args.samples else "traces"))
    out = Path(args.out or CODE.parent / ("output_samples.csv" if args.samples else "output.csv"))
    todo = [c for c in chosen if args.fresh or load_row(trace_dir, c) is None]
    print(f"{len(chosen)} requests, {len(todo)} to run with {args.model}", flush=True)

    failures = {}
    pool = ThreadPoolExecutor(max_workers=args.workers)
    jobs = {pool.submit(runner.run_case, c, args.model, trace_dir): c for c in todo}
    for n, job in enumerate(as_completed(jobs), 1):
        case_id = jobs[job]
        try:
            row = job.result()
            funded = ", ".join(f"{a['ad_variant_id']}@{a['scope']['scope_id']} ${a['allocation_usd']}" for a in row["allocations_json"])
            print(f"[{n}/{len(todo)}] {case_id}: {funded or 'nothing funded'}", flush=True)
        except runner.LimitReached as exc:
            pool.shutdown(wait=False, cancel_futures=True)
            print(f"Stopped at the usage limit: {exc}. Run the same command later to resume.", flush=True)
            return 2
        except Exception as exc:
            failures[case_id] = str(exc)
            print(f"[{n}/{len(todo)}] {case_id}: FAILED {exc}", flush=True)
    pool.shutdown()

    rows = [load_row(trace_dir, c) for c in chosen]
    missing = [c for c, r in zip(chosen, rows) if r is None]
    write_csv(out, [r for r in rows if r])
    print(f"wrote {len(rows) - len(missing)} plans to {out}" + (f", missing {missing}" if missing else ""))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
