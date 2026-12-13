# Token usage and cost

Counts are read from the traces in `traces/`. They cover every attempt, including failed ones.
Costs are list-price equivalents reported by the Claude CLI. The run used a Claude login, so no invoice exists to compare with.

## Agent run

| Measure | Value |
| --- | ---: |
| Requests | 500 |
| Model calls | 2,196 |
| Case restarts | 0 |
| Input tokens (cached and uncached) | 22,273,499 |
| Output tokens | 886,076 |
| Total tokens | 23,159,575 |
| Average tokens per request | 46,319 |
| Estimated total cost | $25.65 |
| Estimated cost per request | $0.0513 |
| Average time per request, including pauses for the usage limit | 153 s |

## Per model

### Agent run that produced output.csv

| Provider | Model | Uncached input | Cache write | Cache read | Output | Total tokens | Cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Anthropic | claude-sonnet-5-5 | 4,392 | 3,732,848 | 18,536,259 | 886,076 | 23,159,575 | 25.65 |
| **All** |  | 4,392 | 3,732,848 | 18,536,259 | 886,076 | 23,159,575 | 25.65 |

### Evaluator's model review (separate from the agent run)

| Provider | Model | Uncached input | Cache write | Cache read | Output | Total tokens | Cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Anthropic | claude-haiku-5-5 | 206 | 1,918,272 | 119,772 | 1,430,450 | 3,468,700 | 1.10 |
| Anthropic | claude-sonnet-5-5 | 16 | 132,719 | 1,842 | 44,682 | 179,259 | 0.98 |
| **All** |  | 222 | 2,050,991 | 121,614 | 1,475,132 | 3,647,959 | 2.08 |

## Overall

Agent and evaluator together: 26,807,534 tokens, $27.73.
