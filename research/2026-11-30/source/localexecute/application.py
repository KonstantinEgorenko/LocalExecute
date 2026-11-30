"""Local application interface over the Windows bootstrap and its durable runs."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from harness.config import ConfigLoader
from harness.sandbox import bootstrap

RUN_ID = re.compile(r"[a-f0-9]{32}")
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


class ApplicationError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class MissionSubmission:
    repository: Path
    objective: str
    confirm_execution: bool = False
    assurance: str = "independent"
    request_id: str | None = None
    worker: str | None = None


def read_json(path: Path):
    path = bootstrap.safe_path(path)
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ApplicationError("EVIDENCE_TOO_LARGE", "Recorded evidence exceeds the read limit")
    try:
        return json.loads(data)
    except (UnicodeError, ValueError) as exc:
        raise ApplicationError("INVALID_EVIDENCE", "Recorded evidence is malformed") from exc


def _run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ApplicationError("INVALID_RUN_ID", "Expected a bootstrap run ID")
    return run_id


def _submission_path(run_id: str) -> Path:
    return bootstrap.safe_path(bootstrap.STATE / "application" / _run_id(run_id))


def _write_json(path: Path, value) -> None:
    path = bootstrap.safe_path(path)
    staged = bootstrap.safe_path(path.with_name(f".{path.name}-{uuid4().hex}.tmp"))
    try:
        with staged.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        staged.rename(path)
    finally:
        staged.unlink(missing_ok=True)


def _launcher(*args: str) -> list[str]:
    if os.name != "nt":
        raise ApplicationError("UNSUPPORTED_PLATFORM", "The supervised application launcher requires Windows")
    powershell = bootstrap.guard.system_exe("WindowsPowerShell/v1.0/powershell.exe")
    return [str(powershell), "-NoProfile", "-File",
            str(bootstrap.ROOT / "scripts/swarm.ps1"), *args]


def _launcher_environment() -> dict[str, str]:
    # Windows PowerShell initializes its own module defaults. PowerShell 7 can
    # leave an incompatible module search path when the client is a Python child.
    return {name: value for name, value in os.environ.items() if name.casefold() != "psmodulepath"}


def _operator(command: str) -> dict:
    try:
        result = subprocess.run(_launcher(command), cwd=bootstrap.ROOT,
                                stdin=subprocess.DEVNULL, capture_output=True, env=_launcher_environment(),
                                encoding="utf-8", errors="strict", timeout=180, check=False)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise ApplicationError("OPERATOR_COMMAND_FAILED", f"{command} could not complete") from exc
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^\{", result.stdout):
        try:
            value, end = decoder.raw_decode(result.stdout[match.start():])
        except ValueError:
            continue
        if not result.stdout[match.start() + end:].strip():
            return {"exit_code": result.returncode, "result": value}
    raise ApplicationError("OPERATOR_COMMAND_FAILED", f"{command} exited {result.returncode} without a structured result")


def doctor() -> dict:
    return _operator("doctor")


def setup() -> dict:
    return _operator("setup")


def submit_mission(submission: MissionSubmission) -> dict:
    from harness.sandbox.project_registry import BASELINE_WORKER, coding_workers

    if submission.confirm_execution is not True:
        raise ApplicationError("CONFIRMATION_REQUIRED", "Explicit live execution confirmation is required")
    repository = submission.repository
    objective = submission.objective.strip()
    if not repository.is_absolute() or not 1 <= len(objective) <= 4000:
        raise ApplicationError("INVALID_SUBMISSION", "An absolute repository path and objective are required")
    _launcher("run")  # Check platform before creating durable submission metadata.
    if submission.assurance not in {"independent", "public-only"}:
        raise ApplicationError("INVALID_ASSURANCE", "Choose independent or public-only verification")
    run_id = _run_id(submission.request_id) if submission.request_id is not None else uuid4().hex
    target = _submission_path(run_id)
    payload = {"repository": str(repository), "objective": objective, "assurance": submission.assurance}
    if submission.worker is not None:
        if submission.worker not in coding_workers():
            raise ApplicationError("INVALID_WORKER", "Choose an enrolled Python Worker")
        if submission.worker != BASELINE_WORKER:
            payload["worker"] = submission.worker
    try:
        target.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        previous = read_json(target / "submission.json")
        if previous is None:
            raise ApplicationError("SUBMISSION_PENDING", "Read this run again before submitting")
        if previous != payload:
            raise ApplicationError("SUBMISSION_CONFLICT", "The request ID is bound to a different submission")
        return {"run_id": run_id, "mode": "LIVE_REQUEST", "status": "ALREADY_SUBMITTED"}
    _write_json(target / "submission.json", payload)
    try:
        subprocess.Popen([sys.executable, "-X", "utf8", "-E", "-B", "-s", "-m",
                          "localexecute.application", "_dispatch", run_id],
                         cwd=bootstrap.ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                         | subprocess.CREATE_NO_WINDOW)
    except OSError as exc:
        _write_json(target / "dispatch.json", {"status": "LAUNCH_ERROR", "exit_code": None})
        raise ApplicationError("DISPATCH_FAILED", "Could not start the supervised dispatcher") from exc
    return {"run_id": run_id, "mode": "LIVE_REQUEST", "status": "SUBMITTED"}


def _dispatch(run_id: str) -> int:
    target = _submission_path(run_id)
    data = read_json(target / "submission.json")
    if not data:
        raise ApplicationError("UNKNOWN_RUN", "Submission metadata is unavailable")
    try:
        # Exclusive log creation also prevents redispatch of an existing submission.
        with bootstrap.safe_path(target / "launcher.log").open("xb") as log:
            proc = subprocess.run(_launcher("run", "--live", "--application-run-id", run_id),
                                  cwd=bootstrap.ROOT, stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=subprocess.STDOUT, check=False,
                                  env=_launcher_environment())
    except FileExistsError:
        return 2
    except OSError:
        _write_json(target / "dispatch.json", {"status": "LAUNCH_ERROR", "exit_code": None})
        return 2
    _write_json(target / "dispatch.json", {"status": "EXITED", "exit_code": proc.returncode})
    get_mission_result(run_id)
    return proc.returncode


def list_missions() -> list[dict]:
    try:
        runs = {entry["id"]: entry for entry in bootstrap.registered_runs()}
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise ApplicationError("RUN_REGISTRY_UNAVAILABLE", "Could not read the supervisor registry") from exc
    for run_id, entry in runs.items():
        request = read_json(bootstrap.STATE / "requests" / f"{run_id}.json") or {}
        entry["objective"] = request.get("objective")
        summary = entry.get("summary") or {}
        entry["outcome"] = {"FAIL": "FAILED", "BLOCKED": "BLOCKED",
                            "INTERRUPTED": "INTERRUPTED"}.get(summary.get("status"))
    for path in bootstrap.safe_path(bootstrap.STATE / "application").glob("*"):
        if RUN_ID.fullmatch(path.name):
            dispatch = read_json(_submission_path(path.name) / "dispatch.json")
            entry = runs.setdefault(path.name, {"id": path.name, "process": "NOT_REGISTERED"})
            entry["dispatch"] = dispatch
            submission = read_json(_submission_path(path.name) / "submission.json") or {}
            entry["objective"] = submission.get("objective") or entry.get("objective")
            qualification = read_json(_submission_path(path.name) / "offline-qualification.json") or {}
            if qualification.get("mode") == "OFFLINE_TEST_DOUBLE":
                entry["mode"] = "OFFLINE_TEST_DOUBLE"
            manifest = read_json(_submission_path(path.name) / "result/manifest.json")
            if manifest:
                from .result_archive import read_archive

                result = read_archive(path.name)
                entry["objective"] = result.get("objective")
                entry["outcome"] = result["terminal_status"]
                entry["public_verification"] = result["public_verification"]
                entry["independent_verification"] = result["independent_verification"]
                entry["artifact_kinds"] = [row["kind"] for row in result["artifacts"]]
                if not entry.get("mission") or result.get("durable_state") in {
                    "COMPLETED", "PUBLIC_COMPLETED", "FAILED", "BLOCKED",
                }:
                    entry.update(mission_id=result["mission_id"], mission={"state": result.get("durable_state")})
    return [{"run_id": entry["id"], "mission_id": entry.get("mission_id"),
             "state": (entry.get("mission") or {}).get("state"), "process": entry["process"],
             "objective": entry.get("objective"), "outcome": entry.get("outcome"),
             "public_verification": entry.get("public_verification"),
             "independent_verification": entry.get("independent_verification"),
             "artifact_kinds": entry.get("artifact_kinds", []),
             "resources": entry.get("summary"), "dispatch": entry.get("dispatch"),
             "mode": entry.get("mode", "RECORDED_LIVE_RUN" if entry["process"] != "NOT_REGISTERED" else "LIVE_REQUEST")}
            for entry in sorted(runs.values(), key=lambda row: row["id"])]


def get_mission_status(run_id: str) -> dict:
    _run_id(run_id)
    for row in list_missions():
        if row["run_id"] == run_id:
            if row["process"] == "RUNNING":
                row["telemetry"] = _telemetry(run_id)
                request = read_json(bootstrap.STATE / "requests" / f"{run_id}.json")
                if request:
                    row["budget_seconds"] = bootstrap.guard.CODING_MISSION_WALL_SECONDS
            return row
    raise ApplicationError("UNKNOWN_RUN", "The run does not exist in the supervisor registry")


def _telemetry(run_id):
    path = bootstrap.safe_path(bootstrap.evidence(run_id) / "resources.jsonl")
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        offset = max(0, stream.seek(0, os.SEEK_END) - 128 * 1024)
        stream.seek(offset)
        tail = stream.read(128 * 1024)
    rows = tail.split(b"\n")
    for line in reversed(rows[bool(offset):-1]):
        row = json.loads(line)
        if row.get("kind") == "sample":
            values = row["values"]
            return {"time": row["time"], **{field: values[field] for field in
                    ("available_ram_bytes", "physical_total_bytes", "cpu_percent", "gpu_used_mib", "job_processes")
                    if field in values}}
    return None


def get_mission_events(run_id: str, *, after_sequence: int = 0, limit: int = 100) -> list[dict]:
    if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise ApplicationError("INVALID_CURSOR", "Use a nonnegative event cursor and a limit of 1–200")
    row = get_mission_status(run_id)
    return _events(row, after_sequence=after_sequence, limit=limit)


def _events(row, *, after_sequence, limit):
    mid = row["mission_id"]
    if not mid:
        return []
    path = bootstrap.safe_path(bootstrap.evidence(row["run_id"]) / "booking/mission/traces" / mid / "mission_trace.jsonl")
    if not path.is_file():
        return []
    events = []
    with path.open("rb") as stream:
        while line := stream.readline(MAX_DOCUMENT_BYTES + 1):
            if len(line) > MAX_DOCUMENT_BYTES:
                raise ApplicationError("EVIDENCE_TOO_LARGE", "A trace record exceeds the read limit")
            if not line.endswith(b"\n"):
                break  # A running writer may not have committed this record yet.
            try:
                record = json.loads(line)
                if record["sequence"] <= after_sequence:
                    continue
                projected = {key: record.get(key) for key in
                             ("sequence", "event_type", "occurred_at", "duration_ms", "actor", "todo_id")}
                if record["event_type"] == "JUDGE_FINISHED":
                    verdict = record.get("payload", {}).get("verdict")
                    if verdict in {"ACCEPT", "REJECT", "RETRY", "REPLAN", "NEEDS_ATTENTION"}:
                        projected["verdict"] = verdict
                if record["event_type"] == "TOOL_CALL_STARTED":
                    action = record.get("payload", {}).get("aci_action")
                    if action in {"VIEW", "SEARCH", "EDIT", "FINISH"}:
                        projected["operation"] = action
                events.append(projected)
            except (ValueError, TypeError, KeyError) as exc:
                raise ApplicationError("INVALID_EVIDENCE", "A trace record is malformed") from exc
            if len(events) == limit:
                break
    return events


def request_stop(run_id: str) -> dict:
    value, code = bootstrap.request_stop(_run_id(run_id))
    return {"exit_code": code, "result": value}


def list_models() -> list[dict]:
    model_config = ConfigLoader(bootstrap.ROOT).load_models()
    try:
        installed = bootstrap.check_models()["models"]
    except bootstrap.PROBE_ERRORS:
        installed = {}
    return [{"id": key, "tag": value.get("ollama_model"), "roles": value.get("roles", []),
             "context": value.get("context", {}), "source": "CONFIGURED",
             "installed": True if key in installed else None,
             "manifest_sha256": installed.get(key, {}).get("manifest_sha256")}
            for key, value in sorted(model_config["models"].items())]


def get_system_resources() -> dict:
    try:
        return bootstrap.check_resources()
    except bootstrap.PROBE_ERRORS as exc:
        raise ApplicationError("RESOURCE_PROBE_FAILED", str(exc)) from exc


def list_projects() -> list[dict]:
    from harness.sandbox.project_registry import projects

    return [{"project_id": project.id, "repository": str(project.root),
             **{key: project.record[key] for key in
                ("profile_id", "editable_files", "allow_new_tests", "assurance_modes")},
             "approved_objectives": project.record.get("approved_objectives") or
             list(dict.fromkeys(row["objective"] for row in project.record["mission_contracts"]))}
            for project in projects()]


def inspect_project(repository: Path, objective: str | None, assurance: str, worker=None) -> dict:
    from harness.sandbox.coding_mission import admits_cart, admits_cart_objective, qualification
    from harness.sandbox.coding_source import CodingAdmissionError, inspect_source
    from harness.sandbox.project_registry import BASELINE_WORKER, find

    try:
        worker = BASELINE_WORKER if worker is None else worker
        if not repository.is_absolute():
            raise CodingAdmissionError("ABSOLUTE_PATH_REQUIRED")
        source = inspect_source(repository)
        project = find(source.root)
        if project is None:
            if not admits_cart(source) or assurance != "independent" or worker != BASELINE_WORKER:
                return {"status": "UNSUPPORTED", "code": "PROJECT_NOT_ENROLLED"}
            if objective and not admits_cart_objective(objective):
                return {"status": "BLOCKED", "code": "OBJECTIVE_NOT_ENROLLED"}
            qualification()
            return {"status": "ADMITTED", "project_id": "legacy-cart"}
        proof = qualification()
        if objective is None:
            goals = (project.record["approved_objectives"] if "approved_objectives" in project.record else
                     [row["objective"] for row in project.record["mission_contracts"] if row["assurance"] == assurance])
            if not goals:
                return {"status": "BLOCKED", "code": "MISSION_CONTRACT_NOT_ENROLLED"}
            objective = goals[0]
        project.approve(source, objective, assurance, proof["integration"], worker=worker,
                        legacy_integration=proof.get("legacy_integration"))
        if project.record["runtime"] != {key: proof[key] for key in ("image", "python")}:
            return {"status": "BLOCKED", "code": "PROJECT_RUNTIME_MISMATCH"}
        return {"status": "ADMITTED", "project_id": project.id, "profile_id": project.record["profile_id"],
                "editable_files": project.editable, "scope": project.scope(source).description(),
                "assurance": assurance}
    except bootstrap.PROBE_ERRORS as exc:
        return {"status": "BLOCKED", "code": str(exc)[:240]}


def get_mission_result(run_id: str) -> dict:
    from .result import compose_result
    from .result_archive import archive, read_archive

    archived = read_archive(run_id)
    if archived is not None:
        return _with_diagnostic(archived)
    status = get_mission_status(run_id)
    view = compose_result(status)
    dispatch_finished = (status.get("dispatch") or {}).get("status") == "EXITED"
    historical_terminal = (status["process"] in {"DEAD", "PID_REUSED"}
                           and bootstrap.safe_path(bootstrap.evidence(run_id) / "resource-summary.json").is_file())
    if view["terminal_status"] and (dispatch_finished or historical_terminal):
        return _with_diagnostic(archive(run_id, view))
    return view


def _with_diagnostic(view):
    if view["terminal_status"] not in {"FAILED", "BLOCKED", "INTERRUPTED"} or view["receipt"]:
        return view
    run_id = view["run_id"]
    path = bootstrap.safe_path(_submission_path(run_id) / "diagnostics/worker.diff")
    identity = path.with_suffix(".json")
    previous = read_json(identity)
    if previous:
        with path.open("rb") as stream:
            content = stream.read(128 * 1024 + 1)
        if (previous["run_id"] != run_id or len(content) > 128 * 1024
                or sha256(content).hexdigest() != previous["sha256"]):
            raise ApplicationError("INVALID_DIAGNOSTIC", "Diagnostic patch failed integrity validation")
        return {**view, "artifacts": [*view["artifacts"], previous["artifact"]]}
    booking = bootstrap.evidence(run_id) / "booking"
    cleanup = read_json(booking / "worktree-cleanup.json") or {}
    for lease in reversed(cleanup.get("leases", [])):
        lease_id = lease.get("lease_id", "")
        if not re.fullmatch(r"wt-[a-f0-9]{24}", lease_id) or lease.get("status") != "RELEASED":
            continue
        stem = booking / "worker-diagnostics" / lease_id
        proof = read_json(stem.with_suffix(".json")) or {}
        if proof.get("disposition") != "DIAGNOSTIC_ONLY" or proof.get("truncated") is not False:
            continue
        source = bootstrap.safe_path(stem.with_suffix(".diff"))
        if not source.is_file():
            continue
        with source.open("rb") as stream:
            content = stream.read(128 * 1024 + 1)
        digest = sha256(content).hexdigest()
        if len(content) > 128 * 1024 or digest != proof.get("diff_sha256"):
            continue
        path.parent.mkdir(exist_ok=True)
        try:
            with path.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            with path.open("rb") as stream:
                if stream.read(128 * 1024 + 1) != content:
                    continue
        artifact = {"kind": "diagnostic_diff", "path": str(path), "sha256": digest}
        try:
            _write_json(identity, {"run_id": run_id, "sha256": digest, "artifact": artifact})
        except FileExistsError:
            pass
        return {**view, "artifacts": [*view["artifacts"], artifact]}
    return view


def list_result_artifacts(run_id: str) -> list[dict]:
    return get_mission_result(run_id)["artifacts"]


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "_dispatch":
        raise SystemExit(2)
    raise SystemExit(_dispatch(sys.argv[2]))
