# Desktop and web interface

![LocalExecute Desktop historical result](desktop-cart-result.jpg)

The screen is a historical real Cart totals result shown by LocalExecute Desktop. It displays the Mission state, changed files, public/independent verification, Judge decision, duration, resources, receipt, test protocol and a patch preview/export. The original repository is not overwritten by export. The project UI includes admission, new Mission, live monitoring, history, results, models, resources and settings. Earlier installed-client qualification checked Unicode, reconnect, duplicate request identity, addressed cancellation and artifact exports. The final 0.1.1 build was rebuilt, but its new unsigned installer did not undergo a separate clean-system install; no binary is distributed.

## Inspect or run the standalone web demo

The public snapshot includes the original [web UI source](source/localexecute_ui/) and [Tauri desktop source](source/desktop/) (including the native bridge, build scripts, Rust dependency lock and frontend assets). The web adapter supports a dependency-free **demo mode** without models, Docker or a Core checkout. From this directory:

```sh
cd source
python -m localexecute_ui.server --port 8765
```

Open http://127.0.0.1:8765 locally; Ctrl+C stops the server. Do **not** supply a control root or real target unless you have a separately qualified Core. Demo data is synthetic; it is not a live coding agent. The Windows developer-build recipe in [source/desktop/README.md](source/desktop/README.md) describes the historical full owner-local checkout. It is retained as source documentation; the selected public source subset is not a standalone Desktop/Core release.

## Source map

- [Worker tooling and edit adapters](source/harness/simple_worker_v2/), [ACI](source/harness/workspace_aci_v2/), [workspace](source/harness/workspace/): structured, revision-bound proposals and scope enforcement.
- [Mission](source/harness/mission/) and [control plane](source/harness/control_plane/): state and durability.
- [Windows lifecycle](source/harness/supervision/windows.py), [resource supervisor](source/harness/sandbox/resource_stability.py), [Docker adapter](source/harness/sandbox/docker_booking.py), [snapshot protocol](source/harness/sandbox/snapshot_protocol.py): ownership, resource boundaries and evidence.
- [Application facade and result archive](source/localexecute/), [trace observer](source/harness/integration/mission_trace_observer.py): local UI/runtime boundary and human-readable outcomes.

These are source excerpts in original layout with their original dependencies. Some imports target omitted components and must not be assumed to resolve. No project registry records, evaluator implementation/expected values, credentials, generated assets, signing keys, local model files, raw traces, historical internal state or installer binaries are included.
