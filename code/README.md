# Campaign budget agent

For each client request, the agent decides which ads to fund, where, and how much. It explains the decision and proposes the next test.

The work is split by what each part is good at:

- **Claude reads and judges.** It picks the governing report, applies placement notes, looks at the images and video frames, and writes the advice.
- **Python calculates and enforces.** Totals, rates, caps, the cutoff date and the budget split never depend on the model's arithmetic.
- **A separate evaluator checks the result.** It recomputes the plan from the raw files with its own code, then a second model call reviews the reasoning.

## Setup

You need Python 3.10 or later, `ffmpeg` and `ffprobe` on the PATH, and the `claude` CLI (`npm install -g @anthropic-ai/claude-code`). There are no Python packages to install.

Sign in once with `claude`, or set `ANTHROPIC_API_KEY` in your shell. `.env.example` lists the variable. The code never reads or stores a key itself.

Place this folder as `code/` next to `dataset/`.

## Run

```bash
python code/main.py                  # writes output.csv for all scored requests
python code/evaluation/main.py       # writes evaluation/evaluation.md and evaluation/usage_report.md
```

`main.py` resumes: cases with an accepted plan in `traces/` are not run again. To reproduce from zero, use `--fresh`, or give `--traces` a new folder.

| Option | Effect |
| --- | --- |
| `--samples` | Runs the 37 sample requests. `evaluation/main.py --samples` then scores them against the worked plans |
| `--cases case_36,case_37` | Runs chosen cases. Add `--out` so that the full output.csv is not replaced |
| `--model`, `--workers` | Model alias (default `sonnet`) and parallel cases (default 6) |
| `--usage-ceiling` | With a Claude login, new cases wait for the reset when a usage window is this full (default 0.85) |
| `evaluation/main.py --no-judge` | Independent checks only, with no model calls |

## How one case runs

1. The model calls `read_request`, `query_performance` and `query_experiments`. Records published after the request's `as_of` are removed before the model sees anything.
2. If the decision depends on what viewers saw, it calls `inspect_creative`. For video it sees frames from the window that actually played.
3. If the request mentions a peer or an old campaign, `query_reference` lists the differences in audience, placement and outcome.
4. The model passes the rules it found to `allocate_budget`: the governing report, ads that fail a placement condition (with the condition quoted word for word), shared caps, minimum counts, block prices. Python returns the exact split.
5. `check_test_feasibility` prices a proposed test against the money left over.
6. `submit_plan` checks the draft and returns problems, such as an unknown source, an unreported A/B test or a number that matches no record. The model fixes them and submits again.

| File | Role |
| --- | --- |
| `campaign_agent/data.py` | Read-only access to one case, with the cutoff applied |
| `campaign_agent/ledger.py` | Pools deliveries, computes costs, rates and intervals |
| `campaign_agent/solver.py` | Budget split and test feasibility |
| `campaign_agent/creative.py` | Images and video frames for the model |
| `campaign_agent/plan.py` | Draft review and output row |
| `campaign_agent/tools_server.py`, `tool_schemas.py` | The tools, served over MCP |
| `campaign_agent/runner.py` | Claude calls, retries, traces |
| `prompts/` | Agent and reviewer instructions |
| `traces/` | One trace per scored case: every tool call, result, retry and token count |

## How comparisons are used

- Each arm is reported with spend, qualifying outcomes, cost and the secondary rate, plus an interval that shows if chance could explain the gap.
- One element gets credit only if it is the only thing that changed. Otherwise the result belongs to the whole ad.
- Deliveries are pooled only when the assignment notes support it.
- An A/B winner still has to pass the secondary limit, eligibility and placement conditions before it gets money.
- A proposed test changes one thing and carries a rule on both metrics. It never changes today's allocation.

## How the evaluator decides

`evaluation/checks.py` imports nothing from the agent. From the raw files it recomputes the budget sum, eligibility, caps in force at the cutoff, the secondary limit, every metric, unused room, citation visibility and test costs. It also confirms in the trace that the evidence was retrieved.

`evaluation/main.py` then gives a small model the raw evidence, the plan and the trace steps, and asks for three grades: evidence, reasoning and decision. A stronger model decides each plan that the small one failed. A case passes only if the checks and all three grades pass.

## Nondeterminism and limits

- **Two prompt versions made the submitted output.csv.** 493 plans came from the first full run. The review then found real faults in 7 plans: a superseded note cited as the source, a test that changed two things, and certainty claimed from small counts. The fix added a plan check for superseded notes and two prompt sentences, and those 7 cases were rerun with the final code. A run from zero with this code uses the final version for every case. Every trace records the run that produced its row.
- Each case ran once. The reviewers do not see images, and the agent sees video as still frames with no sound.

- The model's wording and creative ideas change between runs. The arithmetic does not. Allocations can change only if the model reads a rule differently.
- Creative judgments rest on 8 frames per view. The model can zoom into a moment, but a very short detail can be missed.
- The reviewer does not see images and comes from the same model family, so it can share the agent's blind spots.
- A full run makes thousands of model calls. Measured tokens and cost are in `evaluation/usage_report.md`.
