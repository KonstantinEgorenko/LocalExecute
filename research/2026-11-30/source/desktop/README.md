# LocalExecute Desktop

LocalExecute: Autonomous Agent Harness is a local Windows developer build. Start `localexecute-desktop.exe` or the LocalExecute Desktop shortcut installed by NSIS. The executable uses the owner’s existing LocalExecute Core installation at the absolute path embedded at build time. It requires the pinned Python runtime, the enrolled Git and Docker environment, and WebView2 Evergreen. A live Mission also requires the existing model profiles, qualification and resource admission. Setup uses the same owner launcher as the CLI. Existing Core run IDs, state and archive directories retain their original identities.

## Build

From the repository root, with Node, Rust for the MSVC target and Visual Studio C++ build tools available:

```powershell
$env:SWARM_DESKTOP_CORE = (Resolve-Path '.').Path
node desktop/stage.mjs
cargo build --locked --manifest-path desktop/src-tauri/Cargo.toml
Push-Location desktop
npm exec --package '@tauri-apps/cli@2.12.6' -- tauri bundle --debug --bundles nsis --ci --no-sign --no-binary-patching
Pop-Location
```

Close the application before rebundling. Tauri packages the executable and frontend assets. The current-user NSIS installer expects WebView2 to be present. The installer does not include the Core checkout, Python, Docker, WSL, Ollama, models, or private verification data.

## Project registration

The owner manages `state/bootstrap-17/projects.json` and the separately protected `state/bootstrap-17/project-verifiers/` in the local Core checkout. A repository-supplied manifest grants no authority. The registry is a JSON object with `schema_version: 1` and a `projects` array. Each project record binds the canonical repository and Git metadata paths, approved HEAD and source snapshot, editable files, new-test policy, allowed objectives and assurance modes, and the exact qualified image, Python hash and integration hash. The independent evaluator claim references a hash-checked record in `project-verifiers`. Changes to base identity, evaluator or qualification require a new owner approval.

`benchmarks/desktop20/public/` contains the defective bucket fixture and its public tests. `benchmarks/desktop20/independent.example.json` illustrates the declarative verifier format. Stage only the `public/` contents as the candidate repository. The independent and global expected values stay in the owner approval store. The offline supervisor emits an example registration under its evidence directory.

An explicit public-only request can export a verified patch and test counts. Its public result is separate from the durable independent completion state. Receipt publication uses the existing independent and global verification gates.

## Results and lifecycle

The app starts the existing supervised dispatcher after explicit confirmation. The local request ID is the idempotency key. Closing the app closes the monitor. The supervisor continues owning the run and any cancellation request is addressed to that run.

The application exports validated terminal results under the existing application run record. The stable manifest includes the Mission ID and per-file SHA-256 hashes. Preview and export require a verified manifest and exact artifact bytes. The source repository remains separate from the result patch.

## Offline checks

The supervised commands below use test doubles for model responses. The second command drives the existing Mission controller with real Git, Docker, and signed checks. It exercises the registered fixture, a defective independent control, and the public-only result. The separate lifecycle driver sends a test-only submission through the application facade and pauses at a simulated Worker response so the installed UI can reconnect and address cancellation.

```powershell
$python = '.\state\direct312-validated\Scripts\python.exe'
& $python -X utf8 -E -B -s -m harness.sandbox.resource_stability core-targeted --output state/desktop20/targeted
& $python -X utf8 -E -B -s -m harness.sandbox.resource_stability desktop-offline-e2e --output state/desktop20/offline
```
