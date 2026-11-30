# Final held-out comparison (22D–22F)

Twelve fresh single-source Python tasks, frozen initial Git trees, immutable public tests, signed independent/global assertions and a twelve-hour campaign ceiling. Same Qwen 27B family and same semantic evaluator on reconstructed candidate bytes; semantic correctness is separate from public-test success, sealed submissions and formal completion. The owner-local evidence remains protected.

| Executed configuration | Attempts | Semantically correct patches delivered | Both semantic and public pytest pass | Sealed candidates | Formal completions | Total elapsed |
|---|---:|---:|---:|---:|---:|---:|
| Direct Qwen 27B | 12 | 3 | 2 | n/a (direct reconstruction) | n/a | 543.72 s |
| LocalExecute minimal | 12 | 0 (no candidate evaluated) | 0 | 0 | 0 | 1,369.61 s |
| mini-SWE-agent | NOT_RUN | — | — | — | — | — |
| Aider / OpenCode | NOT_RUN | — | — | — | — | — |
| LocalExecute full | NOT_RUN | — | — | — | — | — |

Nine direct responses were malformed or truncated, all reaching the actual **160 output-token cap**. The planned direct edit allowance was **480**; the shared Worker helper substituted the shorter cap because the direct prompt did not contain the action contract. The direct route therefore used an unintentionally restricted one-response budget, while the minimal route could use multiple responses. No retries were performed. This is **not an equal-budget comparison**. Direct throughput including startup, failed requests, verification and teardown was 19.86 semantically correct patches per worker-hour. The minimal route delivered zero. No sealed minimal candidate was semantically evaluated; its unsubmitted partial changes cannot be classified as correct or incorrect.

| Observed token counts | Direct | Minimal |
|---|---:|---:|
| Input | 1,393 | 96,551 |
| Output | 1,654 | 1,778 |
| Recorded model responses (minimal) | — | 24 |

The minimal route sent roughly 69× as many input tokens. This is campaign-level descriptive overhead, not a controlled single-call latency or causal attribution. All twelve minimal Missions blocked with recovery time exhausted. The result does not support the research hypothesis. It does not establish that every harness is inferior to direct prompting.

The mini-SWE and Aider/OpenCode lanes lacked approved isolated, model-connected runner integrations (Aider unavailable, OpenCode present without a qualified adapter); full LocalExecute was blocked by the strict Judge gate. None may be counted as zero successes or as a competitor defeat.

An earlier eight-case [staging benchmark](../../docs/benchmarks/localexecute-vs-mini-swe-agent.md) used DeepSeek-Coder-V2 16B and different interfaces. On those restricted tasks historical LocalExecute completed 3/8, equal-budget mini-SWE 0/8 (one correct but unsubmitted patch), with 25 vs 32 model generations and 213.41 vs 387.51 server inference seconds. The native eight-generation mini-SWE lane also completed 0/8, but was not budget-matched. That pilot is not evidence about the final public snapshot or general leaderboard performance.

## Reproducibility limits and next experiment (if independently resumed)

The published aggregates are derived from the final owner-local reports; the private benchmark fixtures, verifier implementation/expectations, raw model requests and receipts are not distributed. Historical evidence and original Git snapshots were preserved, and the campaign's owned processes and containers were cleaned up. The new full regression was **4,785 passed / 15 failed / 2 skipped (exit 1)**. Failure categories include native independent acceptance, configuration, transport boundaries and Worker invocation identity. A new comparative study should pre-register exact *wire-level* context/output limits, total attempts and wall time; use publicly reproducible frozen fixtures and independently isolated tests, repeated seeds, paired task order and report semantic correctness, submission/completion and latency separately. No such rerun is claimed here.
