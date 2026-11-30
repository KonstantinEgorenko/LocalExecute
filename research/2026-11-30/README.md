# LocalExecute — frozen research snapshot (2026-11-30)

**Decision: FREEZE_PROJECT. Not production-qualified.** The project explored whether bounded orchestration and objective verification could extract more useful work from affordable local language models than direct prompting. The final experiment did not demonstrate that advantage. The existing public v0.1.0 baseline and its separate historical staging benchmark are retained in the parent repository.

![Historical LocalExecute Desktop result, Cart totals](desktop-cart-result.jpg)

*Actual historical local Desktop result: Cart totals, model-generated patch, 415.66 seconds, public and independent checks and Judge accepted. This is a demonstration of an earlier successful run, not a claim that the final frozen build passed release qualification.*

## Reading guide

- [Engineering retrospective: what helped, what did not, and what to avoid](RETROSPECTIVE.md)
- [Русский обзор](RETROSPECTIVE.ru.md)
- [Final benchmark and limitations](BENCHMARK.md) · [Machine-readable aggregates](RESULTS.json)
- [Desktop source, interface and demo instructions](DESKTOP.md)
- [Source excerpts](source/) · [Public subset integrity manifest](SOURCE_MANIFEST.json)

## Final status

| Check | Final observation |
|---|---|
| Experimental source freeze | PASS; 1,881 source files verified in the owner-local archive |
| Final held-out direct Qwen | 3/12 semantic passes; 2/12 additionally passed public pytest |
| Final minimal LocalExecute | 0/12 sealed candidates; all 12 blocked by recovery budget |
| Comparative experiment | PARTIAL; response budgets mismatched; three other lanes NOT_RUN |
| Full regression | 4,785 passed, 15 failed, 2 skipped; exit 1 |
| Desktop build | Windows developer build 0.1.1 rebuilt; prior installed client checked; new clean installation NOT_RUN |
| Production qualification | NO |

This public snapshot comprises documentation, an inspected historical UI image and selected original source files. It is **not** a complete release or a self-contained Core; owner-local project registrations, protected independent/global evaluators, hidden tests, signing material, models, raw traces and machine-bound unsigned installers are deliberately absent. Exact independent runs cannot be reproduced solely from this subset. The archive remains owner-local. Source is licensed under [Apache-2.0](source/LICENSE); see [NOTICE](source/NOTICE). No additional model inference or release qualification was performed for publication.
